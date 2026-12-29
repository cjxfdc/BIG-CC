"""Recover legacy gate lineage without modifying confirmed plans or execution history."""
import hashlib
import json
import re


def _digest(**fields):
    raw = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _identity(task, node):
    return task["id"], node.get("target", ""), node["question"], tuple(node["options"])


def _follow_edits(draft, inherited):
    """A task rename or retargeting in a single edit does not prove the question was re-entered."""
    current = {_identity(t, n) for t in draft["tasks"] for n in t.get("nodes", [])}
    kept = current & inherited
    moved = {key[2:] for key in inherited - current}
    return kept | {key for key in current if key[2:] in moved}


def _strip(draft, inherited, warning):
    changed = False
    for task in draft["tasks"]:
        nodes = task.get("nodes", [])
        kept = [n for n in nodes if _identity(task, n) not in inherited]
        if len(kept) != len(nodes):
            changed = True
            task.update(nodes=kept, gateWarning=warning, gates="\n".join(
                ("@" + n["target"] + " " if n["target"] else "") +
                "｜".join([n["question"], *n["options"]]) for n in kept))
    return changed


def _variant(original, saved):
    """Check literal fragments around replacement tokens when an older build pruned a list."""
    if original == saved:
        return True
    parts = re.split("〔新材料〕|〔任务〕", saved)
    if len(parts) == 1 or not original.startswith(parts[0]) or not original.endswith(parts[-1]):
        return False
    cursor = len(parts[0])
    for part in parts[1:-1]:
        start = original.find(part, cursor)
        if start < 0:
            return False
        cursor = start + len(part)
    return cursor <= len(original) - len(parts[-1])


def _project(plan, blocked, template):
    """Saved template tasks retain plan order even when every visible field is redacted."""
    result = set()
    indices = {t["id"]: i for i, t in enumerate(plan["tasks"])}
    for i, step in enumerate(template["tasks"]):
        nodes = plan["tasks"][i].get("nodes", [])
        if not any((i, k) in blocked for k in range(len(nodes))):
            continue
        for j, gate in enumerate(step["gates"]):
            if len(nodes) == len(step["gates"]):
                if (i, j) in blocked:
                    result.add((i, j))
                continue
            # v2 may already have removed some nodes. Keep only unambiguous manual matches.
            candidates = [k for k, node in enumerate(nodes)
                          if indices.get(node.get("target")) == gate.get("target")
                          and len(node["options"]) == len(gate["options"])
                          and _variant(node["question"], gate["question"])
                          and all(_variant(a, b) for a, b in zip(node["options"], gate["options"]))]
            if not candidates or any((i, k) in blocked for k in candidates):
                result.add((i, j))
    return result


def _apply_origins(conn, rid, operation, digest, draft, library):
    """Recover template identity from the original request digest when member slots are available."""
    members = [i for i, in conn.execute(
        "SELECT agent_id FROM room_members WHERE room_id=? ORDER BY rowid", (rid,))]
    candidates = []
    tasks = draft["tasks"]
    all_nodes = {_identity(t, n) for t in tasks for n in t.get("nodes", [])}
    if not all_nodes:
        return set()
    for tid, (template, unsafe) in library.items():
        steps = template["tasks"]
        if len(steps) != len(tasks):
            continue
        # Reconstruct the actual mapping, including replacement members with different names.
        slots = {}
        for task, step in zip(tasks, steps):
            slots[step["member"]] = task["agentId"]
            if "auditor" in step:
                slots[step["auditor"]] = task.get("auditorId")
        unused = iter(m for m in members if m not in slots.values())
        mapped = [slots[k] if k in slots else next(unused, None) for k in range(len(template["team"]))]
        exact = _digest(roomId=rid, operationId=operation, templateId=tid,
                        material=draft["goal"], members=mapped) == digest
        matched, blocked = set(), set()
        for i, (task, step) in enumerate(zip(tasks, steps)):
            for node in task.get("nodes", []):
                key = _identity(task, node)
                for j, gate in enumerate(step["gates"]):
                    target = gate.get("target")
                    if (node.get("target", "") == (tasks[target]["id"] if target is not None else "")
                            and node["question"] == gate["question"] and node["options"] == gate["options"]):
                        matched.add(key)
                        if (i, j) in unsafe:
                            blocked.add(key)
        if exact:
            return blocked | (all_nodes - matched)
        if matched == all_nodes:
            candidates.append(blocked)
    if candidates:
        return set().union(*candidates)
    return all_nodes


def _all_slots(template):
    return {(i, j) for i, step in enumerate(template["tasks"]) for j in range(len(step["gates"]))}


def migrate(conn, warning):
    conn.execute("""CREATE TABLE IF NOT EXISTS workflow_gate_exclusions(
        room_id TEXT NOT NULL, batch_id TEXT NOT NULL, task_index INTEGER NOT NULL,
        node_index INTEGER NOT NULL, PRIMARY KEY(batch_id,task_index,node_index))""")
    if conn.execute("SELECT 1 FROM meta WHERE key='matrix_gate_provenance_v3'").fetchone():
        return
    # Replay in insertion order. A saved template can itself become the source of a later batch.
    library, active, batches = {}, {}, {}
    templates = {tid: (name, json.loads(raw)) for tid, name, raw in conn.execute(
        "SELECT id,name,blueprint FROM workflow_templates")}
    events = conn.execute(
        "SELECT rowid,room_id,operation,operation_id,digest,response FROM collaboration_receipts "
        "WHERE operation IN ('apply-template','save-plan','confirm','save-template') ORDER BY rowid").fetchall()
    for key, rid, action, operation, digest, raw in events:
        response = json.loads(raw)
        if action in ("apply-template", "save-plan"):
            draft = response["draft"]
            if action == "apply-template":
                active[rid] = _apply_origins(conn, rid, operation, digest, draft, library)
            if rid not in active:
                continue
            # A removal in any saved revision ends inheritance, even if the same text is retyped.
            active[rid] = _follow_edits(draft, active[rid])
            if _strip(draft, active[rid], warning):
                conn.execute("UPDATE collaboration_receipts SET response=? WHERE rowid=?",
                             (json.dumps(response, ensure_ascii=False), key))
        elif action == "confirm":
            inherited = active.pop(rid, set())
            batch = response["batchId"]
            row = conn.execute("SELECT plan FROM workflow_plans WHERE room_id=? AND batch_id=?",
                               (rid, batch)).fetchone()
            if not row:
                continue
            plan = json.loads(row[0])
            # v2 scrubbed some receipts, but recorded reusableNodes alongside the original plan.
            inherited = _follow_edits(plan, inherited)
            blocked = {(i, j) for i, task in enumerate(plan["tasks"])
                       for j, node in enumerate(task.get("nodes", []))
                       if _identity(task, node) in inherited or
                       ("reusableNodes" in task and node not in task["reusableNodes"])}
            batches.setdefault(rid, {})[batch] = (plan, blocked)
            conn.executemany("INSERT OR IGNORE INTO workflow_gate_exclusions VALUES(?,?,?,?)",
                             [(rid, batch, i, j) for i, j in blocked])
        else:
            tid = response["templateId"]
            if tid not in templates:
                continue
            name, template = templates[tid]
            unsafe = set()
            if template.get("gatePolicy") != "planned" or not batches.get(rid):
                unsafe = _all_slots(template)
            else:
                for batch, (plan, blocked) in batches.get(rid, {}).items():
                    if len(plan["tasks"]) != len(template["tasks"]):
                        continue
                    projected = _project(plan, blocked, template)
                    if _digest(roomId=rid, operationId=operation, batchId=batch, name=name) == digest:
                        unsafe = projected
                        break
                    unsafe.update(projected)
            library[tid] = (template, unsafe)

    for rid, inherited in active.items():
        row = conn.execute("SELECT draft FROM room_collaboration WHERE room_id=? AND phase='discussion'",
                           (rid,)).fetchone()
        if row and inherited:
            draft = json.loads(row[0])
            # Changing or removing the lead resets only the live draft, not its receipts.
            if draft == {}:
                continue
            if _strip(draft, _follow_edits(draft, inherited), warning):
                conn.execute("UPDATE room_collaboration SET draft=?,revision=revision+1,plan_error=? WHERE room_id=?",
                             (json.dumps(draft, ensure_ascii=False), warning, rid))
    # Room deletion can leave old library entries without the receipts needed to verify them.
    for tid, (_, template) in templates.items():
        if tid not in library:
            library[tid] = (template, _all_slots(template))
    for tid, (template, unsafe) in library.items():
        if not unsafe or template.get("gatePolicy") != "planned":
            continue
        for i, step in enumerate(template["tasks"]):
            kept = [g for j, g in enumerate(step["gates"]) if (i, j) not in unsafe]
            if len(kept) != len(step["gates"]):
                step.update(gates=kept, gateWarning=warning)
        conn.execute("UPDATE workflow_templates SET blueprint=? WHERE id=?",
                     (json.dumps(template, ensure_ascii=False), tid))
    conn.execute("INSERT INTO meta(key,value) VALUES('matrix_gate_provenance_v3','1')")
