"""Static guards for the taskbar QML.

The taskbar shows app names and window titles, and a window title can be any
web page's title. Rich text would let such a string load remote images or
links, so every text element must render plain text and the QML must not
reach the network on its own.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASKBAR = (ROOT / "Taskbar.qml").read_text()
QML_FILES = sorted(path for path in ROOT.rglob("*.qml") if ".git" not in path.parts)
# Elements that interpret markup unless told otherwise.
TEXT_ELEMENTS = ("Text", "TextEdit", "Label", "Controls.Label", "Controls.TextArea", "TextArea")
OPENING = re.compile(r"^(\s*)(%s)\s*\{" % "|".join(re.escape(name) for name in TEXT_ELEMENTS))


def text_blocks(source):
    """Yield (line number, element, block text) for each text element."""
    lines = source.splitlines()
    for index, line in enumerate(lines):
        match = OPENING.match(line)
        if not match:
            continue
        depth, block = 0, []
        for current in lines[index:]:
            block.append(current)
            depth += current.count("{") - current.count("}")
            if depth <= 0:
                break
        yield index + 1, match.group(2), "\n".join(block)


def qml_function(name):
    match = re.search(r"^  function " + name + r"\([^\n]*\) \{.*?^  \}", TASKBAR, re.M | re.S)
    return match.group(0) if match else ""


class QmlSecurityTest(unittest.TestCase):
    def test_qml_files_found(self):
        self.assertTrue(QML_FILES, "no QML files to check")

    def test_text_elements_are_plain_text(self):
        for path in QML_FILES:
            for line, element, block in text_blocks(path.read_text()):
                with self.subTest(file=path.name, line=line):
                    self.assertIn("textFormat: Text.PlainText", block,
                                  f"{path.name}:{line} {element} must set textFormat: Text.PlainText")

    def test_no_rich_text_formats(self):
        for path in QML_FILES:
            for number, line in enumerate(path.read_text().splitlines(), 1):
                with self.subTest(file=path.name, line=number):
                    self.assertIsNone(re.search(r"\b(RichText|StyledText|AutoText|MarkdownText)\b", line),
                                      f"{path.name}:{number} uses a markup text format")

    def test_no_remote_urls(self):
        for path in QML_FILES:
            for number, line in enumerate(path.read_text().splitlines(), 1):
                with self.subTest(file=path.name, line=number):
                    self.assertNotRegex(line, r"https?://", f"{path.name}:{number} references a remote URL")

    @unittest.skipUnless(shutil.which("node"), "Node is needed to run QML JavaScript")
    def test_window_app_id_can_only_select_an_icon_by_name(self):
        code = r'''
const Util = {fileUrl: path => "file://" + path};
const Quickshell = {iconPath: name => "image://icon/" + name};
const Qt = {callLater: () => {}};
const root = {
  customIcons: Object.create(null), fallbacks: Object.create(null),
  iconIndex: Object.create(null), lookupIcon: () => {},
  iconSource, isIconName: typeof isIconName === "function" ? isIconName : undefined,
  defaultIconSource: typeof defaultIconSource === "function" ? defaultIconSource : undefined,
};
const ids = [
  "Org.Example_App+1-2", "/example/icon.png", "file:///example/icon.png",
  "image://icon/example", "nested/icon", "nested\\icon", "foo..bar",
  ".", "name\n", "Kelvin",
];
console.log(JSON.stringify(ids.map(appId => iconFor({key: appId, appId, lookup: appId, entry: null}))));
'''
        functions = ("isIconName", "defaultIconSource", "iconSource", "iconFor")
        result = subprocess.run(  # noqa: S603
            [shutil.which("node"), "-e", "\n".join(map(qml_function, functions)) + code],
            capture_output=True, text=True, timeout=5, check=True,
        )
        self.assertEqual(json.loads(result.stdout), [
            "image://icon/org.example_app+1-2", *(["image://icon/application-x-executable"] * 9),
        ])

    def test_dock_and_window_previews_use_the_checked_icon_source(self):
        self.assertRegex(TASKBAR, r"CheckedIconSource\s*\{\s*id: appIcon\s*candidate: root\.iconFor\(button\.app\)")
        self.assertEqual(TASKBAR.count("root.iconFor(button.app)"), 1)
        self.assertIn("source: appIcon.source", TASKBAR)
        self.assertIn("icon: appIcon.source", TASKBAR)

    def checked_icon_component(self):
        component = re.search(r"^  component CheckedIconSource: Process \{.*?^  \}", TASKBAR, re.M | re.S)
        self.assertIsNotNone(component, "local icon sources must be validated in a Process")
        return component.group(0)

    def run_checked_icon_js(self, code, *args):
        component = self.checked_icon_component()
        bindings = {}
        for name in ("path", "source"):
            binding = re.search(rf"^    readonly property \w+ {name}: (.+(?:\n      .+)*)",
                                component, re.M)
            self.assertIsNotNone(binding, f"missing CheckedIconSource.{name} binding")
            bindings[name] = binding.group(1)
        functions = ("droppedPath", "isIconName", "defaultIconSource", "iconSource", "iconFor")
        script = "\n".join(map(qml_function, functions)) + r'''
const Util = {fileUrl: path => "file://" + path.split("/").map(encodeURIComponent).join("/")};
const Quickshell = {iconPath: name => "image://icon/" + name};
const Qt = {callLater: () => {}};
const root = {
  customIcons: Object.create(null), fallbacks: Object.create(null), iconIndex: Object.create(null),
  lookupIcon: () => {}, droppedPath, isIconName, defaultIconSource, iconSource, iconFor,
};
''' + f'''
function checkedSource(candidate, approvedPath) {{
  const path = {bindings["path"]};
  return ({bindings["source"]});
}}
''' + code
        result = subprocess.run(  # noqa: S603
            [shutil.which("node"), "-e", script, *args],
            capture_output=True, text=True, timeout=5, check=True,
        )
        return json.loads(result.stdout)

    def run_icon_check_scenario(self, scenario):
        component = self.checked_icon_component()

        def extract(pattern):
            match = re.search(pattern, component, re.M | re.S)
            self.assertIsNotNone(match, f"missing CheckedIconSource code for {pattern}")
            return match.group(1)

        retry_initial = extract(r"^    property bool retryUsed: ([^\n]+)")
        check_path = extract(r"^    (function checkPath\(\) \{.*?^    \})")
        path_changed = extract(r"^    onPathChanged: (\{.*?^    \})")
        exited = extract(r"^    onExited: (function\([^\n]*\) \{.*?^    \})")
        retry_triggered = extract(r"^      onTriggered: ([^\n]+)")
        return self.run_checked_icon_js(f'''
let path = "", approvedPath = "", checkingPath = "", running = false;
let retryUsed = {retry_initial};
const deferred = [];
Qt.callLater = callback => deferred.push(callback);
const retryTimer = {{
  running: false,
  start() {{ this.running = true; }},
  stop() {{ this.running = false; }},
}};
{check_path}
const iconCheck = {{checkPath}};
function pathChanged() {path_changed}
const onExited = {exited};
function flushDeferred() {{ deferred.splice(0).forEach(callback => callback()); }}
function setCandidate(candidate) {{
  path = droppedPath(candidate);
  pathChanged();
  flushDeferred();
}}
function finishCheck(exitCode, exitStatus = 0) {{
  running = false;
  onExited(exitCode, exitStatus);
  flushDeferred();
}}
function fireRetry() {{
  retryTimer.stop();
  {retry_triggered};
  flushDeferred();
}}
''' + scenario)

    @unittest.skipUnless(shutil.which("node"), "Node is needed to run QML JavaScript")
    def test_local_icon_source_requires_approval_for_the_current_path(self):
        self.assertEqual(self.run_checked_icon_js(r'''
const candidate = "file:///example/current.png";
const approvedPaths = ["", "/example/previous.png", "/example/current.png"];
console.log(JSON.stringify(approvedPaths.map(path => checkedSource(candidate, path))));
'''), ["image://icon/application-x-executable", "image://icon/application-x-executable",
       "file:///example/current.png"])

    @unittest.skipUnless(shutil.which("node"), "Node is needed to run QML JavaScript")
    def test_returning_to_a_local_icon_requires_fresh_approval(self):
        self.assertEqual(self.run_icon_check_scenario(r'''
const first = "file:///example/first.png";
const other = "file:///example/other.png";
setCandidate(first);
finishCheck(0);
const sources = [checkedSource(first, approvedPath)];
setCandidate(other);
setCandidate(first);
sources.push(checkedSource(first, approvedPath));
finishCheck(0);  // The check for the other path finishes first.
sources.push(checkedSource(first, approvedPath));
finishCheck(0);
sources.push(checkedSource(first, approvedPath));
console.log(JSON.stringify(sources));
'''), ["file:///example/first.png", "image://icon/application-x-executable",
       "image://icon/application-x-executable", "file:///example/first.png"])

    @unittest.skipUnless(shutil.which("node"), "Node is needed to run QML JavaScript")
    def test_local_icon_timeout_retries_once_and_keeps_approval_until_retry_fails(self):
        self.assertEqual(self.run_icon_check_scenario(r'''
const first = "file:///example/first.png";
setCandidate(first);
finishCheck(0);
checkPath();
finishCheck(124);
const afterTimeout = [running, retryTimer.running, checkedSource(first, approvedPath)];
fireRetry();
const duringRetry = [running, checkedSource(first, approvedPath)];
finishCheck(124);
const afterRetry = [running, retryTimer.running, checkedSource(first, approvedPath)];
setCandidate("file:///example/other.png");
finishCheck(124);
console.log(JSON.stringify([afterTimeout, duringRetry, afterRetry, retryTimer.running]));
'''), [[False, True, "file:///example/first.png"], [True, "file:///example/first.png"],
       [False, False, "image://icon/application-x-executable"], True])

    def test_local_icon_retry_timer_does_not_repeat(self):
        timer = re.search(r"^    readonly property Timer retryTimer: Timer \{(.*?)^    \}",
                          self.checked_icon_component(), re.M | re.S)
        self.assertIsNotNone(timer, "missing local icon retry timer")
        repeat = re.search(r"\brepeat\s*:\s*([^;\n]+)", timer.group(1))
        if repeat:
            self.assertEqual(repeat.group(1).strip(), "false")

    @unittest.skipUnless(shutil.which("node"), "Node is needed to run QML JavaScript")
    def test_local_icon_requires_exit_zero_and_normal_exit_status(self):
        self.assertEqual(self.run_icon_check_scenario(r'''
const exits = [[1, 0], [124, 0], [0, 1], [0, 0]];
const sources = exits.map(([exitCode, exitStatus], index) => {
  const candidate = `file:///example/icon-${index}.png`;
  setCandidate(candidate);
  finishCheck(exitCode, exitStatus);
  return checkedSource(candidate, approvedPath);
});
console.log(JSON.stringify(sources));
'''), ["image://icon/application-x-executable"] * 3 + ["file:///example/icon-3.png"])

    @unittest.skipUnless(shutil.which("node"), "Node is needed to run QML JavaScript")
    def test_desktop_entry_and_fallback_fifo_stay_out_of_image_source(self):
        button = re.search(r"^  component AppButton: Item \{.*?^  \}", TASKBAR, re.M | re.S)
        self.assertIsNotNone(button)
        candidate = re.search(r"^    CheckedIconSource \{\n      id: appIcon\n      candidate: (.+)",
                              button.group(0), re.M)
        image_source = re.search(r"^      Image \{\n(?:^        [^\n]+\n)*?^        source: (.+)",
                                 button.group(0), re.M)
        self.assertIsNotNone(candidate)
        self.assertIsNotNone(image_source)
        with tempfile.TemporaryDirectory(prefix="taskbar-icon-fifo-") as directory:
            pipe = Path(directory) / "icon pipe.png"
            os.mkfifo(pipe)
            result = self.run_checked_icon_js(f'''
const [pipe, pipeUrl] = process.argv.slice(1);
root.fallbacks.example = {{icon: pipeUrl}};
const result = [{{icon: pipe}}, null].map(entry => {{
  const button = {{app: {{appId: "example", key: "example", lookup: "example", entry}}}};
  const candidate = {candidate.group(1)};
  const appIcon = {{candidate, source: checkedSource(candidate, "")}};
  return [candidate, {image_source.group(1)}];
}});
console.log(JSON.stringify(result));
''', str(pipe), pipe.as_uri())
            self.assertEqual(result, [[pipe.as_uri(), "image://icon/application-x-executable"]] * 2)

    def test_local_icon_path_check_accepts_only_regular_files(self):
        command = re.search(r'command: \[(.*), checkingPath\]', self.checked_icon_component())
        self.assertIsNotNone(command, "the path must be a separate process argument")
        args = json.loads("[" + command.group(1) + "]")
        with tempfile.TemporaryDirectory(prefix="taskbar-icon-types-") as directory:
            base = Path(directory)
            regular = base / "icon with spaces.png"
            regular.touch()
            alias = base / "alias.png"
            alias.symlink_to(regular)
            pipe = base / "pipe.png"
            os.mkfifo(pipe)
            for path, expected in ((regular, 0), (alias, 0), (base, 1), (pipe, 1),
                                   (base / "missing.png", 1), (Path("/dev/null"), 1)):
                with self.subTest(path=path):
                    result = subprocess.run(  # noqa: S603
                        [*args, str(path)], timeout=5, check=False,
                    )
                    self.assertEqual(result.returncode, expected)

    @unittest.skipUnless(shutil.which("node"), "Node is needed to run QML JavaScript")
    def test_external_key_dictionaries_have_no_object_prototype(self):
        factory = re.search(r"  function newDictionary\([^\n]*\) \{[^\n]*\}", TASKBAR)
        self.assertIsNotNone(factory, "missing null-prototype dictionary factory")
        code = factory.group(0).strip() + r'''
const map = newDictionary();
["__proto__", "constructor", "toString"].forEach((key, index) => { map[key] = index; });
console.log(JSON.stringify([
  map["__proto__"], map["constructor"], map["toString"],
  Object.getPrototypeOf(map), Object.keys(map)
]));
'''
        result = subprocess.run(  # noqa: S603
            [shutil.which("node"), "-e", code], capture_output=True, text=True,
            timeout=5, check=True,
        )
        self.assertEqual(
            json.loads(result.stdout),
            [0, 1, 2, None, ["__proto__", "constructor", "toString"]],
        )
        self.assertNotRegex(TASKBAR, r"\(\{\}\)|Object\.assign\(\{\}")
        for assignment in (
            "var map = root.newDictionary()",
            "var seen = root.newDictionary()",
            "var config = root.newDictionary()",
            "var known = root.newDictionary(root.fallbacks)",
            "root.pendingIconIndex = root.newDictionary()",
        ):
            with self.subTest(assignment=assignment):
                self.assertIn(assignment, TASKBAR)


if __name__ == "__main__":
    unittest.main()
