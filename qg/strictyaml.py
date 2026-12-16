"""Strict YAML for the files a repository keeps in YAML (the playwright surface map)."""

from typing import Any

import yaml

from qg.util import die


class StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses duplicate keys, merge keys, aliases, anchors and explicit tags."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        """Rejects aliases, anchors and explicit tags before the node is composed."""
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent):
            raise yaml.YAMLError(f"YAML aliases are not allowed (line {event.start_mark.line + 1})")
        if getattr(event, "anchor", None) is not None:
            raise yaml.YAMLError(f"YAML anchors are not allowed (line {event.start_mark.line + 1})")
        if getattr(event, "tag", None) is not None:
            raise yaml.YAMLError(
                f"explicit YAML tags are not allowed (line {event.start_mark.line + 1})"
            )
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        """Builds a mapping, refusing a repeated key and the `<<` merge key."""
        if not isinstance(node, yaml.MappingNode):
            raise yaml.YAMLError("expected a mapping")
        found: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=True)
            if key == "<<":
                raise yaml.YAMLError(
                    f"merge key '<<' is not allowed (line {key_node.start_mark.line + 1})"
                )
            if key in found:
                raise yaml.YAMLError(f"duplicate key {key!r} (line {key_node.start_mark.line + 1})")
            found[key] = self.construct_object(value_node, deep=deep)
        return found


def load_yaml(text: str, source: str) -> Any:
    """Parses `text` strictly (see StrictLoader); exits naming `source` on any error."""
    try:
        return yaml.load(text, Loader=StrictLoader)
    except yaml.YAMLError as exc:
        die(f"{source}: {exc}")
