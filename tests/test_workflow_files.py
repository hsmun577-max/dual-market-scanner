"""GitHub refuses a workflow file with a repeated key, and then runs none of its jobs,
scheduled ones included. PyYAML quietly keeps the last value, so check for repeats here."""
import pathlib
import unittest

import yaml

WORKFLOWS = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"


class _NoRepeatLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise ValueError(f"repeated key {key!r} on line {key_node.start_mark.line + 1}")
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_NoRepeatLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


class WorkflowFileTests(unittest.TestCase):
    def test_no_repeated_keys(self):
        files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(workflow=path.name):
                yaml.load(path.read_text(encoding="utf-8"), Loader=_NoRepeatLoader)

    def test_repeat_is_caught(self):
        with self.assertRaises(ValueError):
            yaml.load("env:\n  A: 1\n  A: 2\n", Loader=_NoRepeatLoader)


if __name__ == "__main__":
    unittest.main()
