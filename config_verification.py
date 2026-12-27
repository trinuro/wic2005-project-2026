import yaml
from yangson import DataModel
from yangson.enumerations import ContentType
from yangson.exceptions import SchemaError, SemanticError, YangTypeError, RawMemberError

def validate_switch_topology(devices: list[dict], switch_to_switch: list) -> None:
    """Validate that switches form a 2-edge-connected graph with >= 3 switches.

    Every switch must have at least 2 links to distinct switches and no link may
    be a bridge (cut-edge), ensuring a backup path exists if any single link fails.
    """
    switch_names = [d["name"] for d in devices]
    if len(switch_names) < 3:
        raise ValueError(
            f"At least 3 switches are required so every switch has a backup path (got {len(switch_names)})."
        )

    adj: dict[str, list[str]] = {name: [] for name in switch_names}
    seen_edges: set[tuple[str, str]] = set()
    for item in switch_to_switch:
        if isinstance(item, dict):
            src, dst = item.get("src"), item.get("dst")
        else:
            src, dst = item
        if src == dst or src not in adj or dst not in adj:
            raise ValueError(f"Invalid switch-to-switch link: {src!r} <-> {dst!r}")
        edge = (src, dst) if src < dst else (dst, src)
        if edge in seen_edges:
            raise ValueError(f"Duplicate switch-to-switch link: {src!r} <-> {dst!r}")
        seen_edges.add(edge)
        adj[src].append(dst)
        adj[dst].append(src)

    low_degree = sorted(sw for sw, nbrs in adj.items() if len(nbrs) < 2)
    if low_degree:
        raise ValueError(
            "Every switch must have at least 2 links to distinct switches for a backup path. "
            f"Insufficient links: {low_degree}"
        )

    # Tarjan's bridge-finding algorithm verifies both connectivity and 2-edge-connectivity.
    disc: dict[str, int] = {}
    low: dict[str, int] = {}
    bridges: list[tuple[str, str]] = []
    timer = 0

    def dfs(u: str, parent: str | None) -> None:
        nonlocal timer
        disc[u] = low[u] = timer
        timer += 1
        for v in adj[u]:
            if v == parent:
                continue
            if v not in disc:
                dfs(v, u)
                low[u] = min(low[u], low[v])
                if low[v] > disc[u]:
                    bridges.append((u, v) if u < v else (v, u))
            else:
                low[u] = min(low[u], disc[v])

    start = switch_names[0]
    dfs(start, None)
    if len(disc) != len(switch_names):
        unreached = sorted(set(switch_names) - set(disc))
        raise ValueError(
            f"Switch topology must be connected. Unreachable from {start!r}: {unreached}"
        )
    if bridges:
        raise ValueError(
            f"Switch topology has single-link bridge(s) without a backup path: {sorted(bridges)}"
        )


def verify(config: dict, dest_to_venv: str) -> bool:
    if not yang_verification(config, dest_to_venv, ctype=ContentType.config):
        return False
    underlay = config.get("teras:underlay", {})
    connections = config.get("teras:connections", {})
    try:
        validate_switch_topology(
            underlay.get("devices", []),
            connections.get("switch-to-switch", []),
        )
    except ValueError as exc:
        print(f"[!] Topology validation failed: {exc}")
        return False
    return True

def verify_running_config(config: dict, dest_to_venv: str = ".env") -> bool:
    """Validate an exported running configuration including config-false state."""
    return yang_verification(config, dest_to_venv, ctype=ContentType.all)

def read_config_tmp(yang_path: str = "config/intent.yaml"):
    with open(yang_path, 'r') as file:
        model = yaml.safe_load(file)
    return model

def yang_verification(model, path_to_venv: str = ".env", *, ctype: ContentType = ContentType.config):
    path_to_default_modules = f"{path_to_venv}/share/yang/modules/ietf" 
    dm = DataModel.from_file('YANG/teras-library.json',["./YANG", path_to_default_modules])
    try:
        inst = dm.from_raw(model)
        inst.validate(ctype=ctype)
    
    except SchemaError as e:
        print(f"[!] Model did not follow schema: {e}")
        return False
    except SemanticError as e:
        print(f"[!] Model did not follow a semantic rule: {e}")
        return False
    except YangTypeError as e:
        print(f"[!] Model did not follow required YANG Type: {e}")
        return False
    except RawMemberError as e:
        print(f"[!] Perhaps you should add the prefix in front of key: {e}")
        return False
    except Exception as e:
        print(f"[!] Miscellaneous errors: {e}")
        return False
    return True
    

if __name__ == "__main__":
    model = read_config_tmp()
    yang_verification(model, ".env")
