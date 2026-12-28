"""Defaults and optional branch from the shipped generation workflow."""

CHECKPOINT_PLACEHOLDER = "choose-a-checkpoint.safetensors"
UPSCALER_PLACEHOLDER = "choose-an-upscaler.pth"


def upscale_loaders(workflow, *, include_custom_outputs=False):
    """Resolve model loaders connected to the hires switch or custom outputs."""
    canvas = "nodes" in workflow
    if canvas:
        kind = "type"
        nodes = {str(node["id"]): node for node in workflow["nodes"]}
        links = {link[0]: str(link[1]) for link in workflow["links"]}

        def upstream(node):
            return {
                slot["name"]: links[slot["link"]]
                for slot in node.get("inputs", ())
                if slot.get("link") in links
            }

    else:
        kind = "class_type"
        nodes = workflow

        def upstream(node):
            return {
                name: value[0]
                for name, value in node.get("inputs", {}).items()
                if isinstance(value, list)
                and len(value) == 2
                and isinstance(value[0], str)
                and type(value[1]) is int
            }

    switch = nodes.get("108", {})
    if switch.get(kind) != "ComfySwitchNode":
        loaders = [
            node for node in nodes.values() if node.get(kind) == "UpscaleModelLoader"
        ]
        if len(loaders) <= 1:
            return loaders
        if not include_custom_outputs:
            return []
        roots = [key for key, node in nodes.items() if node.get(kind) == "SaveImage"]
    else:
        roots = [upstream(switch).get("on_true")]
    pending, seen, loaders = roots, set(), []
    while pending:
        key = pending.pop()
        if key in seen or key not in nodes:
            continue
        seen.add(key)
        node = nodes[key]
        if node.get(kind) == "UpscaleModelLoader":
            loaders.append(node)
        else:
            pending.extend(upstream(node).values())
    return loaders


def omit_example_hires(workflow):
    """Keep the switch's normal path and remove the exclusive hires path."""
    nodes = {node["id"]: node for node in workflow["nodes"]}
    switch = nodes.get(108, {})
    if switch.get("type") != "ComfySwitchNode":
        raise ValueError("The workflow has no recognized optional hires switch.")
    links = workflow["links"]
    link_by_id = {link[0]: link for link in links}
    branches = {
        slot["name"]: link_by_id[slot["link"]]
        for slot in switch["inputs"]
        if slot["name"] in ("on_false", "on_true")
    }
    original = branches["on_false"]

    def upstream(starts, edges):
        parents = {}
        for edge in edges:
            parents.setdefault(edge[3], []).append(edge[1])
        pending, seen = list(starts), set()
        while pending:
            key = pending.pop()
            if key not in seen:
                seen.add(key)
                pending.extend(parents.get(key, ()))
        return seen

    candidate = upstream([branches["on_true"][1]], links) - upstream(
        [original[1]], links
    )
    if 108 in candidate or original[1] == 108:
        raise ValueError("The optional hires switch is cyclic.")
    rewired = [
        [link[0], original[1], original[2], *link[3:]] if link[1] == 108 else link
        for link in links
        if link[3] != 108
    ]
    protected = upstream(nodes.keys() - candidate - {108}, rewired)
    discarded = (candidate - protected) | {108}
    placeholder_loaders = {
        node["id"]
        for node in upscale_loaders(workflow)
        if UPSCALER_PLACEHOLDER in (node.get("widgets_values_named") or {}).values()
        or any(
            value == UPSCALER_PLACEHOLDER
            for value in (
                node["widgets_values"].values()
                if isinstance(node["widgets_values"], dict)
                else node["widgets_values"]
            )
        )
    }
    if placeholder_loaders - discarded:
        raise ValueError("Other nodes need the missing upscaler.")
    kept = [
        link
        for link in rewired
        if link[1] not in discarded and link[3] not in discarded
    ]
    workflow["links"] = kept
    workflow["nodes"] = [
        node for node in workflow["nodes"] if node["id"] not in discarded
    ]
    output_links = {}
    for link in kept:
        output_links.setdefault((link[1], link[2]), []).append(link[0])
    for node in workflow["nodes"]:
        for index, slot in enumerate(node.get("outputs", [])):
            if (
                isinstance(slot.get("links"), list)
                or (node["id"], index) in output_links
            ):
                slot["links"] = output_links.get((node["id"], index), [])
