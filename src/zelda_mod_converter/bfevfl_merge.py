"""EventFlow (.bfevfl) 3-way flowchart merger built on leoetlino's `evfl` library.

Handles multi-mod edits to shared BotW flowcharts such as:
- Pack/TitleBG.pack::EventFlow/Demo025_0.bfevfl (tail-chaining multiple mods' resident subflows,
  e.g. Second Wind's Aoc3Resident + Rise of the Phantoms' PhantomGanonWhisper)
- Pack/TitleBG.pack::EventFlow/Demo001_0.bfevfl, Demo017_0.bfevfl, GetDemo.bfevfl
- Pack/Bootup.pack::EventFlow/AutoPlacement_*.bfevfl
"""

from __future__ import annotations

import copy
import io
from typing import Any, Sequence

import evfl
from evfl.common import Index, StringHolder, make_index, make_rindex

BFEVFL_MAGIC = b"BFEVFL"


def is_bfevfl(data: bytes) -> bool:
    return len(data) >= 32 and data[:6] == BFEVFL_MAGIC


def _actor_key(actor: evfl.Actor) -> tuple[str, str, str]:
    return (actor.identifier.name, actor.identifier.sub_name, actor.argument_name)


def _freeze_val(v: Any) -> Any:
    if isinstance(v, dict):
        return ("D", tuple((str(k), _freeze_val(val)) for k, val in sorted(v.items())))
    if isinstance(v, list):
        return ("L", tuple(_freeze_val(x) for x in v))
    if isinstance(v, evfl.ActorIdentifier):
        return ("AI", v.name, v.sub_name)
    if isinstance(v, evfl.Argument):
        return ("ARG", str(v))
    if isinstance(v, bool):
        return ("B", v)
    return ("V", type(v).__name__, v)


def _freeze_params(params: evfl.Container | None) -> Any:
    if params is None:
        return None
    return _freeze_val(params.data)


def _clone_params(params: evfl.Container | None) -> evfl.Container | None:
    if params is None:
        return None
    c = evfl.Container()
    c.data = copy.deepcopy(params.data)
    return c


def _merge_params(
    van_p: evfl.Container | None,
    mod_p: evfl.Container | None,
    cur_p: evfl.Container | None,
) -> evfl.Container | None:
    if _freeze_params(mod_p) == _freeze_params(van_p):
        return _clone_params(cur_p)
    if _freeze_params(cur_p) == _freeze_params(van_p):
        return _clone_params(mod_p)
    if van_p is not None and mod_p is not None and cur_p is not None:
        out = evfl.Container()
        out.data = copy.deepcopy(cur_p.data)
        for k in list(van_p.data.keys()):
            if k not in mod_p.data and k in out.data and _freeze_val(out.data[k]) == _freeze_val(van_p.data[k]):
                del out.data[k]
        for k, v in mod_p.data.items():
            if k not in van_p.data or _freeze_val(v) != _freeze_val(van_p.data[k]):
                out.data[k] = copy.deepcopy(v)
        return out
    return _clone_params(mod_p)


def _event_sig(ev: evfl.Event) -> Any:
    d = ev.data
    cls = type(d).__name__
    if isinstance(d, evfl.event.ActionEvent):
        return (
            cls,
            _actor_key(d.actor.v),
            d.actor_action.v.v,
            _freeze_params(d.params),
            d.nxt.v.name if d.nxt.v else None,
        )
    if isinstance(d, evfl.event.SwitchEvent):
        return (
            cls,
            _actor_key(d.actor.v),
            d.actor_query.v.v,
            _freeze_params(d.params),
            tuple((k, v.v.name) for k, v in sorted(d.cases.items())),
        )
    if isinstance(d, evfl.event.SubFlowEvent):
        return (
            cls,
            d.res_flowchart_name,
            d.entry_point_name,
            _freeze_params(d.params),
            d.nxt.v.name if d.nxt.v else None,
        )
    if isinstance(d, evfl.event.SubFlowSwitchEvent):
        return (
            cls,
            d.res_flowchart_name,
            d.entry_point_name,
            _freeze_params(d.params),
            tuple((k, v.v.name) for k, v in sorted(d.cases.items())),
        )
    if isinstance(d, evfl.event.ForkEvent):
        return (
            cls,
            tuple(f.v.name for f in d.forks),
            d.join.v.name,
        )
    if isinstance(d, evfl.event.JoinEvent):
        return (cls, d.nxt.v.name if d.nxt.v else None)
    if isinstance(d, evfl.event.ReturnEvent):
        return (cls, d.value)
    return (cls,)


def _flowchart_sig(fc: evfl.Flowchart) -> Any:
    return (
        fc.name,
        tuple((_actor_key(a), tuple(x.v for x in a.actions), tuple(x.v for x in a.queries)) for a in fc.actors),
        tuple((ep.name, ep.main_event.v.name if ep.main_event.v else None) for ep in fc.entry_points),
        tuple((ev.name, _event_sig(ev)) for ev in fc.events),
    )


def _ensure_actor(fc: evfl.Flowchart, actor_map: dict[tuple[str, str, str], evfl.Actor], src_actor: evfl.Actor) -> evfl.Actor:
    key = _actor_key(src_actor)
    dst = actor_map.get(key)
    if dst is None:
        dst = evfl.Actor()
        dst.identifier = evfl.ActorIdentifier(src_actor.identifier.name, src_actor.identifier.sub_name)
        dst.argument_name = src_actor.argument_name
        dst.concurrent_clips = src_actor.concurrent_clips
        dst.params = _clone_params(src_actor.params)
        fc.actors.append(dst)
        actor_map[key] = dst
    existing_actions = {x.v for x in dst.actions}
    for act in src_actor.actions:
        if act.v not in existing_actions:
            dst.actions.append(StringHolder(act.v))
            existing_actions.add(act.v)
    existing_queries = {x.v for x in dst.queries}
    for q in src_actor.queries:
        if q.v not in existing_queries:
            dst.queries.append(StringHolder(q.v))
            existing_queries.add(q.v)
    return dst


def _find_action_holder(actor: evfl.Actor, name: str) -> StringHolder:
    for h in actor.actions:
        if h.v == name:
            return h
    h = StringHolder(name)
    actor.actions.append(h)
    return h


def _find_query_holder(actor: evfl.Actor, name: str) -> StringHolder:
    for h in actor.queries:
        if h.v == name:
            return h
    h = StringHolder(name)
    actor.queries.append(h)
    return h


def _populate_event_data(
    dst_ev: evfl.Event,
    src_ev: evfl.Event,
    fc: evfl.Flowchart,
    actor_map: dict[tuple[str, str, str], evfl.Actor],
    ev_map: dict[str, evfl.Event],
    name_remap: dict[str, str],
) -> None:
    def _resolve(name: str) -> evfl.Event:
        mapped = name_remap.get(name, name)
        return ev_map[mapped]

    sd = src_ev.data
    if isinstance(sd, evfl.event.ActionEvent):
        dd = evfl.event.ActionEvent()
        actor = _ensure_actor(fc, actor_map, sd.actor.v)
        dd.actor = make_rindex(actor)
        dd.actor_action = make_rindex(_find_action_holder(actor, sd.actor_action.v.v))
        dd.params = _clone_params(sd.params)
        dd.nxt = make_index(_resolve(sd.nxt.v.name)) if sd.nxt.v else Index()
        dst_ev.data = dd
    elif isinstance(sd, evfl.event.SwitchEvent):
        dd = evfl.event.SwitchEvent()
        actor = _ensure_actor(fc, actor_map, sd.actor.v)
        dd.actor = make_rindex(actor)
        dd.actor_query = make_rindex(_find_query_holder(actor, sd.actor_query.v.v))
        dd.params = _clone_params(sd.params)
        dd.cases = {k: make_rindex(_resolve(v.v.name)) for k, v in sd.cases.items()}
        dst_ev.data = dd
    elif isinstance(sd, evfl.event.SubFlowEvent):
        dd = evfl.event.SubFlowEvent()
        dd.res_flowchart_name = sd.res_flowchart_name
        dd.entry_point_name = sd.entry_point_name
        dd.params = _clone_params(sd.params)
        dd.nxt = make_index(_resolve(sd.nxt.v.name)) if sd.nxt.v else Index()
        dst_ev.data = dd
    elif isinstance(sd, evfl.event.SubFlowSwitchEvent):
        dd = evfl.event.SubFlowSwitchEvent()
        dd.res_flowchart_name = sd.res_flowchart_name
        dd.entry_point_name = sd.entry_point_name
        dd.params = _clone_params(sd.params)
        dd.cases = {k: make_rindex(_resolve(v.v.name)) for k, v in sd.cases.items()}
        dst_ev.data = dd
    elif isinstance(sd, evfl.event.ForkEvent):
        dd = evfl.event.ForkEvent()
        dd.join = make_rindex(_resolve(sd.join.v.name))
        dd.forks = [make_rindex(_resolve(f.v.name)) for f in sd.forks]
        dst_ev.data = dd
    elif isinstance(sd, evfl.event.JoinEvent):
        dd = evfl.event.JoinEvent()
        dd.nxt = make_index(_resolve(sd.nxt.v.name)) if sd.nxt.v else Index()
        dst_ev.data = dd
    elif isinstance(sd, evfl.event.ReturnEvent):
        dst_ev.data = evfl.event.ReturnEvent(sd.value)


def _tail_chain_nxt(start_ev: evfl.Event, append_ev: evfl.Event) -> bool:
    """Walk start_ev's `.nxt` linear chain to its `nxt=None` tail and link `append_ev` there."""
    cur: evfl.Event | None = start_ev
    visited: set[str] = set()
    while cur is not None and cur.name not in visited:
        if cur.name == append_ev.name:
            return True  # Already in chain
        visited.add(cur.name)
        d = cur.data
        if not hasattr(d, "nxt"):
            return False
        if d.nxt.v is None:
            d.nxt = make_index(append_ev)
            return True
        cur = d.nxt.v
    return False


def _collect_referenced_event_names(fc: evfl.Flowchart) -> set[str]:
    refs: set[str] = set()
    for ep in fc.entry_points:
        if ep.main_event.v:
            refs.add(ep.main_event.v.name)
    for ev in fc.events:
        d = ev.data
        if hasattr(d, "nxt") and d.nxt.v:
            refs.add(d.nxt.v.name)
        if hasattr(d, "cases"):
            for target in d.cases.values():
                if target.v:
                    refs.add(target.v.name)
        if hasattr(d, "forks"):
            for f in d.forks:
                if f.v:
                    refs.add(f.v.name)
        if hasattr(d, "join") and d.join.v:
            refs.add(d.join.v.name)
    return refs


def merge_bfevfl_bytes(mod_blobs: Sequence[bytes], vanilla_blob: bytes | None) -> bytes:
    """3-way merge multiple Switch .bfevfl flowcharts relative to vanilla using `evfl`."""
    if vanilla_blob is None or not is_bfevfl(vanilla_blob):
        return mod_blobs[-1]
    try:
        van_ef = evfl.EventFlow()
        van_ef.read(vanilla_blob)
    except Exception:
        return mod_blobs[-1]
    if van_ef.flowchart is None or van_ef.timeline is not None:
        return mod_blobs[-1]

    van_fc = van_ef.flowchart
    van_sig = _flowchart_sig(van_fc)

    changed: list[tuple[bytes, evfl.EventFlow]] = []
    for blob in mod_blobs:
        if not is_bfevfl(blob):
            continue
        try:
            mef = evfl.EventFlow()
            mef.read(blob)
            if mef.flowchart is None or mef.timeline is not None:
                continue
            if _flowchart_sig(mef.flowchart) != van_sig:
                changed.append((blob, mef))
        except Exception:
            continue

    if not changed:
        return vanilla_blob
    if len(changed) == 1:
        return changed[0][0]

    # Build fresh working copy from vanilla
    merged_ef = evfl.EventFlow()
    merged_ef.read(vanilla_blob)
    mfc = merged_ef.flowchart
    assert mfc is not None

    van_events: dict[str, evfl.Event] = {e.name: e for e in van_fc.events}
    van_eps: dict[str, evfl.EntryPoint] = {ep.name: ep for ep in van_fc.entry_points}

    actor_map: dict[tuple[str, str, str], evfl.Actor] = {_actor_key(a): a for a in mfc.actors}
    ev_map: dict[str, evfl.Event] = {e.name: e for e in mfc.events}
    ep_map: dict[str, evfl.EntryPoint] = {ep.name: ep for ep in mfc.entry_points}

    try:
        for mod_idx, (_, mef) in enumerate(changed):
            mod_fc = mef.flowchart
            assert mod_fc is not None
            mod_events: dict[str, evfl.Event] = {e.name: e for e in mod_fc.events}

            # 1) Union actors & their actions/queries
            for ma in mod_fc.actors:
                _ensure_actor(mfc, actor_map, ma)

            # 2) Pre-register newly added events from this mod (deduping colliding names from earlier mods)
            added_mod_events: list[evfl.Event] = []
            name_remap: dict[str, str] = {}
            for mev in mod_fc.events:
                if mev.name in van_events:
                    continue
                target_name = mev.name
                if target_name in ev_map:
                    if _event_sig(ev_map[target_name]) == _event_sig(mev):
                        name_remap[mev.name] = target_name
                        continue
                    suffix = 1
                    while f"{mev.name}_m{mod_idx}_{suffix}" in ev_map:
                        suffix += 1
                    target_name = f"{mev.name}_m{mod_idx}_{suffix}"
                name_remap[mev.name] = target_name
                new_ev = evfl.Event()
                new_ev.name = target_name
                mfc.events.append(new_ev)
                ev_map[target_name] = new_ev
                added_mod_events.append(mev)

            # 3) Populate newly added events now that all targets exist in ev_map
            for mev in added_mod_events:
                dst_ev = ev_map[name_remap[mev.name]]
                _populate_event_data(dst_ev, mev, mfc, actor_map, ev_map, name_remap)

            # 4) Apply modifications on existing vanilla events
            for ev_name, van_ev in van_events.items():
                mod_ev = mod_events.get(ev_name)
                if mod_ev is None:
                    continue
                if _event_sig(mod_ev) == _event_sig(van_ev):
                    continue
                cur_ev = ev_map.get(ev_name)
                if cur_ev is None:
                    cur_ev = evfl.Event()
                    cur_ev.name = ev_name
                    mfc.events.append(cur_ev)
                    ev_map[ev_name] = cur_ev
                    _populate_event_data(cur_ev, mod_ev, mfc, actor_map, ev_map, name_remap)
                    continue

                vd, md, cd = van_ev.data, mod_ev.data, cur_ev.data
                if type(vd) is not type(md) or type(cd) is not type(md):
                    _populate_event_data(cur_ev, mod_ev, mfc, actor_map, ev_map, name_remap)
                    continue

                # Merge params if present
                if hasattr(md, "params"):
                    cd.params = _merge_params(vd.params, md.params, cd.params)

                # Merge actor/action/query/subflow identity if changed vs vanilla
                if isinstance(md, evfl.event.ActionEvent):
                    if _actor_key(md.actor.v) != _actor_key(vd.actor.v) or md.actor_action.v.v != vd.actor_action.v.v:
                        actor = _ensure_actor(mfc, actor_map, md.actor.v)
                        cd.actor = make_rindex(actor)
                        cd.actor_action = make_rindex(_find_action_holder(actor, md.actor_action.v.v))
                elif isinstance(md, evfl.event.SwitchEvent):
                    if _actor_key(md.actor.v) != _actor_key(vd.actor.v) or md.actor_query.v.v != vd.actor_query.v.v:
                        actor = _ensure_actor(mfc, actor_map, md.actor.v)
                        cd.actor = make_rindex(actor)
                        cd.actor_query = make_rindex(_find_query_holder(actor, md.actor_query.v.v))
                elif isinstance(md, (evfl.event.SubFlowEvent, evfl.event.SubFlowSwitchEvent)):
                    if md.res_flowchart_name != vd.res_flowchart_name:
                        cd.res_flowchart_name = md.res_flowchart_name
                    if md.entry_point_name != vd.entry_point_name:
                        cd.entry_point_name = md.entry_point_name
                elif isinstance(md, evfl.event.ReturnEvent):
                    if md.value != vd.value:
                        cd.value = md.value

                # Merge .nxt with automatic tail-chaining when multiple mods append to a vanilla nxt=None node!
                if hasattr(md, "nxt"):
                    van_nxt = vd.nxt.v.name if vd.nxt.v else None
                    mod_nxt = md.nxt.v.name if md.nxt.v else None
                    cur_nxt = cd.nxt.v.name if cd.nxt.v else None
                    if mod_nxt != van_nxt:
                        if mod_nxt is None:
                            if cur_nxt == van_nxt:
                                cd.nxt = Index()
                        else:
                            mapped_target = name_remap.get(mod_nxt, mod_nxt)
                            target_ev = ev_map[mapped_target]
                            if van_nxt is None and cur_nxt is not None and cur_nxt != mapped_target:
                                # Both an earlier mod and this mod appended a chain to the same vanilla leaf!
                                if not _tail_chain_nxt(cd.nxt.v, target_ev):
                                    cd.nxt = make_index(target_ev)
                            else:
                                cd.nxt = make_index(target_ev)

                # Merge SwitchEvent / SubFlowSwitchEvent cases by key
                if hasattr(md, "cases"):
                    van_cases = {k: v.v.name for k, v in vd.cases.items()}
                    mod_cases = {k: v.v.name for k, v in md.cases.items()}
                    # Deletions
                    for k, v_t in van_cases.items():
                        if k not in mod_cases and k in cd.cases and cd.cases[k].v.name == v_t:
                            del cd.cases[k]
                    # Additions / modifications
                    for k, m_t in mod_cases.items():
                        if k not in van_cases or m_t != van_cases[k]:
                            mapped_t = name_remap.get(m_t, m_t)
                            cd.cases[k] = make_rindex(ev_map[mapped_t])

                # Merge ForkEvent branches
                if isinstance(md, evfl.event.ForkEvent):
                    van_forks = [f.v.name for f in vd.forks]
                    mod_forks = [f.v.name for f in md.forks]
                    cur_fork_names = [f.v.name for f in cd.forks]
                    for fn in mod_forks:
                        if fn not in van_forks:
                            mapped_fn = name_remap.get(fn, fn)
                            if mapped_fn not in cur_fork_names:
                                cd.forks.append(make_rindex(ev_map[mapped_fn]))
                                cur_fork_names.append(mapped_fn)
                    if md.join.v.name != vd.join.v.name:
                        cd.join = make_rindex(ev_map[name_remap.get(md.join.v.name, md.join.v.name)])

            # 5) Merge entry points
            for mep in mod_fc.entry_points:
                mod_main = mep.main_event.v.name if mep.main_event.v else None
                if mep.name not in van_eps:
                    if mep.name not in ep_map:
                        new_ep = evfl.EntryPoint(mep.name)
                        if mod_main is not None:
                            new_ep.main_event = make_index(ev_map[name_remap.get(mod_main, mod_main)])
                        new_ep.variable_defs = copy.deepcopy(mep.variable_defs)
                        mfc.entry_points.append(new_ep)
                        ep_map[mep.name] = new_ep
                    elif mod_main is not None:
                        ep_map[mep.name].main_event = make_index(ev_map[name_remap.get(mod_main, mod_main)])
                else:
                    vep = van_eps[mep.name]
                    van_main = vep.main_event.v.name if vep.main_event.v else None
                    if mod_main != van_main:
                        ep_map[mep.name].main_event = (
                            make_index(ev_map[name_remap.get(mod_main, mod_main)]) if mod_main is not None else Index()
                        )
                    for vk, vv in mep.variable_defs.items():
                        if vk not in vep.variable_defs:
                            ep_map[mep.name].variable_defs[vk] = copy.deepcopy(vv)

            # 6) Safe deletions: remove vanilla events deleted by this mod ONLY if unmodified and unreferenced
            referenced = _collect_referenced_event_names(mfc)
            for ev_name, van_ev in van_events.items():
                if ev_name not in mod_events and ev_name in ev_map and ev_name not in referenced:
                    if _event_sig(ev_map[ev_name]) == _event_sig(van_ev):
                        mfc.events.remove(ev_map[ev_name])
                        del ev_map[ev_name]

        # Re-link Actor.argument_entry_point if any actor had one
        for ma in mfc.actors:
            if ma.argument_entry_point.v and ma.argument_entry_point.v.name in ep_map:
                ma.argument_entry_point = make_index(ep_map[ma.argument_entry_point.v.name])

        buf = io.BytesIO()
        merged_ef.write(buf)
        out_bytes = buf.getvalue()
        # Verify round-trip parseability before returning
        verify_ef = evfl.EventFlow()
        verify_ef.read(out_bytes)
        return out_bytes
    except Exception:
        return changed[-1][0]
