"""The probe records what a test file reached, without changing what it does."""
import json, os, subprocess, sys
from pathlib import Path
import pytest

TOOLS = Path(__file__).resolve().parents[1]
PLUGIN = TOOLS / "cmp" / "plugin"

POLICY_FILE = '''import yaml
from pathlib import Path
PATH = Path(__file__).parent / "brain_selection_policy.yaml"
def _whole():
    return yaml.safe_load(PATH.read_text())
def section(name):
    return dict(_whole().get(name) or {})
def sections():
    return dict(_whole())
'''
SPINE = '''KINDS = ("a.one", "b.two")
class Spine:
    def publish(self, kind, say, **fields):
        return kind
def publish(kind, say, **fields):
    return kind
def read(after=0, limit=None):
    return []
def find(ref):
    return []
def follow_into_log():
    return None
'''
TESTS = {
    "test_section.py": "from backend.core import policy_file\ndef test_x():\n    assert policy_file.section(name='alpha') == {'k': 1}\n    assert policy_file.section.__name__ == 'section'\n",
    "test_whole.py": ("import yaml\nfrom backend.core import policy_file\ndef test_x():\n    assert 'alpha' in policy_file.sections()\n"
                      "    assert policy_file.sections.__name__ == 'sections' and yaml.safe_load.__name__ == 'safe_load'\n"),
    "test_raw.py": "from pathlib import Path\nimport yaml\ndef test_x():\n    assert yaml.safe_load(Path('backend/core/brain_selection_policy.yaml').read_text())['alpha']\n",
    "test_whole_iterated.py": "from backend.core import policy_file\ndef test_x():\n    assert sorted(policy_file.sections()) == ['alpha', 'beta']\n",
    "test_whole_dumped.py": "import json\nfrom backend.core import policy_file\ndef test_x():\n    assert json.loads(json.dumps(policy_file.sections()))['beta'] == {'k': 2}\n",
    "test_whole_copied.py": "from backend.core import policy_file\ndef test_x():\n    assert {**policy_file.sections()}['beta'] == {'k': 2}\n",
    "test_raw_get.py": ("import yaml\ndef test_x():\n    with open('backend/core/brain_selection_policy.yaml') as f:\n"
                        "        whole = yaml.load(f, Loader=yaml.SafeLoader)\n    assert whole.get('beta') == {'k': 2} and 'gamma' not in whole\n"),
    "test_text.py": "from pathlib import Path\ndef test_x():\n    assert 'beta:' in Path('backend/core/brain_selection_policy.yaml').read_text()\n",
    "test_dumped_back.py": ("import yaml\ndef test_x():\n    whole = yaml.safe_load(open('backend/core/brain_selection_policy.yaml'))\n"
                            "    whole['beta']['k'] = 3\n"
                            "    for dump in (yaml.safe_dump, yaml.dump, lambda d: yaml.dump(d, Dumper=getattr(yaml, 'CSafeDumper', yaml.SafeDumper))):\n"
                            "        assert yaml.safe_load(dump(whole)) == {'alpha': {'k': 1}, 'beta': {'k': 3}}\n"),
    "test_other_yaml.py": "import yaml\ndef test_x():\n    assert yaml.safe_load(open('data/other.yaml'))['alpha'] == 9\n",
    "test_data.py": "def test_x():\n    assert open('data/seed.json').read() == '{}'\n",
    "test_spine.py": ("from backend.core import event_spine as es\n"
                      "def test_x():\n    assert es.publish('a.one', 'hi') == 'a.one'\n"
                      "    assert es.Spine().publish('b.two', 'x') == 'b.two'\n"
                      "    assert es.Spine().publish(kind='a.one', say='y') == 'a.one'\n"),
    "test_reader.py": "from backend.core import event_spine as es\ndef test_x():\n    assert es.find('x') == []\n",
    "test_none.py": "def test_x():\n    assert True\n",
    "test_child_reads.py": ("import subprocess, sys\ndef test_x():\n"
                            "    code = \"import backend.core.event_spine; print(open('data/other.yaml').read())\"\n"
                            "    assert 'zeta' in subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True).stdout\n"),
    "test_child_spine.py": ("import subprocess, sys\ndef test_x():\n"
                            "    code = \"import backend.core.event_spine as s; s.read()\"\n"
                            "    subprocess.run([sys.executable, '-c', code], check=True)\n"),
    "test_child_handed.py": ("import shutil, subprocess\ndef test_x():\n"
                             "    assert subprocess.run([shutil.which('cat'), 'data/seed.json'], capture_output=True, text=True).stdout == '{}'\n"),
    "test_source_text.py": "from pathlib import Path\ndef test_x():\n    assert 'def section' in Path('backend/core/policy_file.py').read_text()\n",
    "test_imports_source.py": "from backend.core import policy_file\ndef test_x():\n    assert policy_file.section\n",
    "test_nested.py": ("import subprocess, sys\ndef test_x():\n"
                       "    done = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '-p', 'cmp_probe', 'tests/test_data.py'],"
                       " capture_output=True, text=True)\n    assert '1 passed' in done.stdout, done.stdout\n"),
    "test_other_site.py": ("import os, subprocess, sys\ndef test_x():\n"
                           "    env = {**os.environ, 'PYTHONPATH': os.environ['PYTHONPATH'] + os.pathsep + os.path.abspath('othersite')}\n"
                           "    out = subprocess.run([sys.executable, '-c', 'import os; print(os.environ.get(\"OTHER_SITE\"))'], env=env, capture_output=True, text=True)\n"
                           "    assert out.stdout.strip() == 'ran', out.stderr\n"),
}


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("repo")
    (root / "backend/core").mkdir(parents=True)
    for pkg in ("backend", "backend/core"):
        (root / pkg / "__init__.py").write_text("")
    (root / "backend/core/policy_file.py").write_text(POLICY_FILE)
    (root / "backend/core/event_spine.py").write_text(SPINE)
    (root / "backend/core/brain_selection_policy.yaml").write_text("alpha:\n  k: 1\nbeta:\n  k: 2\n")
    (root / "data").mkdir()
    (root / "data/seed.json").write_text("{}")
    (root / "data/other.yaml").write_text("alpha: 9\nzeta: 1\n")
    (root / "tests").mkdir()
    for name, text in TESTS.items():
        (root / "tests" / name).write_text(text)
    (root / "pytest.ini").write_text("[pytest]\n")
    (root / "othersite").mkdir()
    (root / "othersite/sitecustomize.py").write_text("import os\nos.environ['OTHER_SITE'] = 'ran'\n")
    return root


def probe(tree, name, tmp_path):
    out = tmp_path / f"{name}.json"
    env = {**os.environ, "CMP_PROBE_OUT": str(out), "PYTHONPATH": f"{PLUGIN}{os.pathsep}{tree}"}
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "cmp_probe", f"tests/{name}"],
                          cwd=tree, env=env, capture_output=True, text=True, timeout=300)
    assert "1 passed" in done.stdout, done.stdout[-1500:]
    return json.loads(out.read_text())


def test_a_section_read_is_named_and_the_function_is_unchanged(tree, tmp_path):
    seen = probe(tree, "test_section.py", tmp_path)
    assert seen["policy"] == ["alpha"]
    assert "backend/core/policy_file.py" in seen["modules"] and "backend/core/brain_selection_policy.yaml" in seen["opened"]


def test_a_section_looked_up_in_a_whole_copy_is_that_section_alone(tree, tmp_path):
    assert probe(tree, "test_whole.py", tmp_path)["policy"] == ["alpha"]
    raw = probe(tree, "test_raw.py", tmp_path)                       # the file parsed by the reader itself
    assert raw["policy"] == ["alpha"] and "backend/core/policy_file.py" not in raw["modules"]
    assert probe(tree, "test_raw_get.py", tmp_path)["policy"] == ["beta", "gamma"]   # a key asked for is read


@pytest.mark.parametrize("name", ["test_whole_iterated.py", "test_whole_dumped.py", "test_whole_copied.py",
                                  "test_text.py", "test_dumped_back.py"])
def test_every_key_read_or_the_file_read_as_text_is_the_whole_file(tree, tmp_path, name):
    assert "*" in probe(tree, name, tmp_path)["policy"]


def test_another_yaml_file_is_not_the_policy(tree, tmp_path):
    seen = probe(tree, "test_other_yaml.py", tmp_path)
    assert seen["policy"] == [] and seen["opened"] == ["data/other.yaml"]


def test_a_data_file_opened_is_recorded_and_source_is_not(tree, tmp_path):
    seen = probe(tree, "test_data.py", tmp_path)
    assert seen["opened"] == ["data/seed.json"]
    assert not any(path.endswith((".py", ".pyc")) for path in seen["opened"])


def test_published_kinds_and_spine_reads_are_recorded(tree, tmp_path):
    seen = probe(tree, "test_spine.py", tmp_path)
    assert seen["kinds"] == ["a.one", "b.two"] and seen["spine_reader"] is False
    reader = probe(tree, "test_reader.py", tmp_path)
    assert reader["kinds"] == [] and reader["spine_reader"] is True


def test_a_file_that_reaches_nothing_records_nothing(tree, tmp_path):
    seen = probe(tree, "test_none.py", tmp_path)
    assert seen["policy"] == [] and seen["kinds"] == [] and seen["opened"] == [] and seen["spine_reader"] is False
    assert seen["modules"] == ["tests/test_none.py"] and seen["threads"] >= 1          # only the test file itself


def test_without_an_output_the_probe_installs_nothing(tree, tmp_path):
    env = {key: value for key, value in os.environ.items() if key != "CMP_PROBE_OUT"}
    env["PYTHONPATH"] = f"{PLUGIN}{os.pathsep}{tree}"
    code = "import sys, cmp_probe; from backend.core import policy_file; print(hasattr(policy_file.section, '_cmp_probe'), any(type(f).__name__ == '_Finder' for f in sys.meta_path))"
    done = subprocess.run([sys.executable, "-c", code], cwd=tree, env=env, capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "False False", done.stderr[-800:]


# ------------------------------------------------------------------ what the test's child processes reach
def test_a_child_python_process_is_followed_and_its_reads_merged(tree, tmp_path):
    seen = probe(tree, "test_child_reads.py", tmp_path)
    assert seen["children"] == "followed"
    assert "data/other.yaml" in seen["opened"] and "backend/core/event_spine.py" in seen["modules"]
    assert not (tmp_path / "test_child_reads.py.json.children").exists()          # the children's folder is gone


def test_a_spine_read_only_a_child_made_marks_the_test_a_spine_reader(tree, tmp_path):
    seen = probe(tree, "test_child_spine.py", tmp_path)
    assert seen["children"] == "followed" and seen["spine_reader"] is True


def test_a_file_handed_to_a_child_program_is_reached(tree, tmp_path):
    seen = probe(tree, "test_child_handed.py", tmp_path)
    assert seen["opened"] == ["data/seed.json"]


def test_source_read_as_text_is_reached_and_an_import_is_a_module_not_a_read(tree, tmp_path):
    read = probe(tree, "test_source_text.py", tmp_path)
    assert read["opened"] == ["backend/core/policy_file.py"] and "backend/core/policy_file.py" not in read["modules"]
    imported = probe(tree, "test_imports_source.py", tmp_path)
    assert "backend/core/policy_file.py" in imported["modules"] and "backend/core/policy_file.py" not in imported["opened"]


def test_a_nested_pytest_never_writes_the_test_process_report(tree, tmp_path):
    seen = probe(tree, "test_nested.py", tmp_path)
    assert "tests/test_nested.py" in seen["modules"] and "data/seed.json" in seen["opened"]   # the nested run, merged


def test_a_sitecustomize_the_process_already_had_still_runs(tree, tmp_path):
    seen = probe(tree, "test_other_site.py", tmp_path)
    assert seen["children"] == "followed"
