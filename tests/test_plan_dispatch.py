import json
from types import SimpleNamespace
import pytest
from resource_librarian.registry import Context
from resource_librarian import effort


def plan(tasks=None):
    return dict(plan_id='p1',server='geo',tasks=tasks or [task('t1')])


def task(tid, deps=(), tier=3):
    return dict(task_id=tid,tier=tier,graph_id='g1',anchors=['entity:f'],instruction='Describe.',depends_on=list(deps))


class FakeMcp:
    def status(self):
        return {'geo':dict(enabled=True,accepted=True,connected=True)}
    def tool_names(self, server):
        return ['mcp__geo__compile_task_packet','mcp__geo__list_graphs']


@pytest.fixture
def world(monkeypatch):
    import resource_librarian.tools.plan_dispatch as pd
    fetched=[]
    def call(ctx, server, tool, arguments):
        if tool=='list_graphs':
            return {'graphs':[dict(graph_id='g1',snapshot_id='s1')]}
        fetched.append(arguments)
        return dict(packet_version='task-packet-v1',graph_id='g1',snapshot_id='s1',instruction='Describe.',
            anchors=[dict(ref='entity:f',cite_as='g/entity:f',text='def f(x): return x')],boundary=[],
            upstream=arguments['upstream'],handles=['g/entity:f'])
    monkeypatch.setattr(pd, '_call_external',call)
    def run(ctx, tier, packet):
        return dict(inputs=[dict(name='x',cite='g/entity:f'),dict(name='ghost',cite='bad')],
                    outputs=[dict(name='y',cite='g/entity:f')],calls=[],claims=[dict(text='do not forward',cite='g/entity:f')],not_determinable=[]), {'model':'fake','attempts':1}
    monkeypatch.setattr(pd, '_run_task',run)
    return pd, Context(tier='contribute',extras={'mcp':FakeMcp(),'effort':effort.profile(1)}), fetched


@pytest.mark.parametrize('tasks,code', [([task('t1',['t2']),task('t2',['t1'])],'PLAN_CYCLE'),
    ([task('t1',['missing'])],'PLAN_UNKNOWN_DEPENDENCY'),
    ([task('t'+str(i),tier=1) for i in range(6)],'PLAN_TOO_LARGE_FOR_EFFORT'),
    ([task('t1'),task('t1')],'PLAN_SHAPE'),([task('t1',tier=True)],'PLAN_SHAPE')])
def test_preflight_has_zero_external_calls(world,tasks,code):
    pd,ctx,calls=world
    with pytest.raises(ValueError,match='^'+code): pd.dispatch_plan(ctx,plan(tasks))
    assert calls==[]


def test_dependency_ports_only_and_receipts(world):
    pd,ctx,calls=world
    out=pd.dispatch_plan(ctx,plan([task('t3',['t2'],1),task('t2',['t1'],2),task('t1')]))
    assert out['waves']==[['t1'],['t2'],['t3']]
    assert out['results']['t1']['verification']['closure_strength']=='none'
    up=calls[1]['upstream']
    assert up==[dict(task_id='t1',ref='entity:f',cite='g/entity:f',inputs=[dict(name='x',cite='g/entity:f')],outputs=[dict(name='y',cite='g/entity:f')])]
    assert 'do not forward' not in json.dumps(up)
    assert out['results']['t1']['receipt']['task_id']=='t1'
    assert out['stale']==[]


def test_no_model_dry_run_compiles_each_code_packet_without_dispatch(world, monkeypatch):
    pd, ctx, calls = world
    monkeypatch.setattr(pd, '_run_task', lambda *args: pytest.fail('dry run dispatched a model'))
    out = pd.dispatch_plan(ctx, plan([task('t1'), task('t2', ['t1'], 2)]), dry_run=True)
    assert out['dry_run']
    assert all(r['state'] == 'planned' and not r['model_dispatched'] for r in out['results'].values())
    assert len(calls) == 2


def test_packet_failure_skips_transitive_dependants(world,monkeypatch):
    pd,ctx,calls=world
    original = pd._call_external
    monkeypatch.setattr(pd,'_call_external',lambda c,s,t,a: original(c,s,t,a) if t=='list_graphs' else {'error':'broken'})
    out=pd.dispatch_plan(ctx,plan([task('t1'),task('t2',['t1']),task('t3',['t2'])]))
    assert [out['results'][t]['state'] for t in ('t1','t2','t3')]==['failed','skipped','skipped']


def test_stale_snapshot_is_explicit(world,monkeypatch):
    pd,ctx,calls=world
    orig=pd._call_external
    monkeypatch.setattr(pd,'_call_external',lambda c,s,t,a: {'graphs':[dict(graph_id='g1',snapshot_id='s2')]} if t=='list_graphs' else orig(c,s,t,a))
    out=pd.dispatch_plan(ctx,plan())
    assert out['stale']==['t1'] and out['results']['t1']['scope_error']=='STALE_SCOPE'


def test_bundle_caps():
    from resource_librarian.agent_runtime import BUNDLES,MAX_BUNDLE_TOOLS
    for name in ('map','execute'):
        assert 'dispatch_plan' in BUNDLES[name].names
        assert len(BUNDLES[name].names)<=MAX_BUNDLE_TOOLS


def test_cap_is_per_wave_and_not_total(world):
    pd,ctx,calls=world
    out=pd.dispatch_plan(ctx,plan([task('t1',tier=1),task('t2',['t1'],1)]))
    assert out['waves']==[['t1'],['t2']]


def test_cancellation_prevents_all_fetches_and_helpers(world):
    import threading
    pd,ctx,calls=world
    ctx.extras['cancel']=threading.Event();ctx.extras['cancel'].set()
    out=pd.dispatch_plan(ctx,plan())
    assert out['results']['t1']['state']=='failed' and calls==[]


def test_non_geo_server_names_are_supported(world):
    pd,ctx,calls=world
    ctx.extras['mcp'].status=lambda: {'selected':dict(enabled=True,accepted=True,connected=True)}
    ctx.extras['mcp'].tool_names=lambda s:['mcp__selected__compile_task_packet','mcp__selected__list_graphs']
    p=plan();p['server']='selected'
    assert pd.dispatch_plan(ctx,p)['results']['t1']['state']=='ok'


def test_missing_anchor_fails_instead_of_running_empty_context(world,monkeypatch):
    pd,ctx,calls=world;orig=pd._call_external
    def call(*a):
        out=orig(*a)
        if a[2]=='compile_task_packet':out['anchors']=[]
        return out
    monkeypatch.setattr(pd,'_call_external',call)
    out=pd.dispatch_plan(ctx,plan())
    assert out['results']['t1']['state']=='failed'
    assert out['results']['t1']['error']=='ANCHOR_OMITTED'


def test_real_clerk_path_preserves_payload_and_receipt(monkeypatch):
    from resource_librarian.tools import plan_dispatch as pd,staging
    from resource_librarian import clerk
    class Endpoint:
        concurrency=1
        read_route={'model':'fixture','context_tokens':32768,
                    'visible_output_tokens':1800,'reasoning_reserve_tokens':0}
        def complete(self,payload,repair):
            assert payload['task']=='code_block_contract'
            return json.dumps(dict(inputs=[],outputs=[],calls=[],claims=[],not_determinable=[])),'fixture'
    monkeypatch.setattr(staging,'clerk_endpoint',lambda ctx:Endpoint())
    packet=dict(packet_version='task-packet-v1',instruction='Describe.',anchors=[],boundary=[],upstream=[],handles=[])
    answer,receipt=pd._run_task(Context(),3,packet)
    assert receipt['model']=='fixture' and receipt['attempts']==1
    assert answer['inputs']==[] and 'value' not in receipt


def test_external_path_uses_registry_and_checks_decoded_errors(monkeypatch):
    from resource_librarian.tools import plan_dispatch as pd
    calls=[]
    def call(name,args,ctx):
        calls.append(name)
        return dict(content=json.dumps({'error':{'code':'refused'}}))
    monkeypatch.setattr(pd.REGISTRY,'call',call)
    with pytest.raises(ValueError,match='EXTERNAL_CALL_FAILED'):
        pd._call_external(Context(),'selected','compile_task_packet',{})
    assert calls==['mcp__selected__compile_task_packet']


def test_core_expansion_keeps_broker_and_read_only_checks():
    from resource_librarian.tools import plan_dispatch as pd
    from resource_librarian.registry import REGISTRY,ToolSpec,Card
    name='mcp__fixture__compile_task_packet';calls=[]
    class Broker:
        def check(self,spec,args,ctx,preview=None):
            calls.append('broker'); return 'allowed'
    ctx=Context(tier='contribute',extras=dict(enforce_active_bundle=True,active_bundle=['dispatch_plan'],broker=Broker()))
    def fn(ctx,**args):calls.append('server');return dict(content='{"ok":true}')
    spec=ToolSpec(name=name,fn=fn,tier='contribute',effect='read',card=Card('fixture'),external=True,needs_vault=False,schema={'type':'object'})
    REGISTRY.register(spec)
    try:
        assert pd._call_external(ctx,'fixture','compile_task_packet',{})=={'ok':True}
        assert calls==['broker','server']
        REGISTRY.unregister(name)
        from dataclasses import replace
        REGISTRY.register(replace(spec,effect='write'));calls.clear()
        with pytest.raises(ValueError,match='EXTERNAL_CALL_FAILED'):
            pd._call_external(ctx,'fixture','compile_task_packet',{})
        assert not calls
    finally:REGISTRY.unregister(name)


def test_real_helper_path_keeps_helper_allowlist(tmp_path):
    from resource_librarian.tools import plan_dispatch as pd
    from resource_librarian.tools.delegate import HELPER_TOOLS
    from resource_librarian.providers import Provider,Reply
    from resource_librarian.init import init
    from resource_librarian.vault import Vault
    class Fixture(Provider):
        def chat(self,system,messages,tools,**kwargs):
            assert {t.name for t in tools}<=HELPER_TOOLS
            assert all(not t.name.startswith('mcp__') for t in tools)
            return Reply(text=json.dumps(dict(inputs=[],outputs=[],calls=[],claims=[],not_determinable=[])))
    init(tmp_path/'vault');ctx=Context(tier='contribute',vault=Vault(tmp_path/'vault'),extras={'helper_provider':lambda tier:Fixture()})
    packet=dict(packet_version='task-packet-v1',instruction='Describe.',anchors=[],boundary=[],upstream=[],handles=[])
    answer,receipt=pd._run_task(ctx,2,packet)
    assert answer['inputs']==[] and receipt['steps']==1


def test_each_finished_node_is_reported_as_it_lands(world, vault, monkeypatch):
    import threading
    from dataclasses import replace
    from resource_librarian.work_service import WorkService

    pd,ctx,calls=world
    ctx = replace(ctx, vault=vault)
    service = WorkService(vault)
    ticket = service.create(ctx, {
        "objective": "Collect two independent findings",
        "owner": "person",
        "type": "research_extraction",
        "acceptance": ["both keyed findings are retained"],
        "sources": [{"id": "a", "reason": "fixture", "tool": "read_file",
                     "arguments": {"path": "evidence.txt"}}],
        "budget": {"usd": 1, "seconds": 60, "calls": 10, "output_tokens": 1024},
    }, "incremental-results")

    original_call = pd._call_external
    def call_with_task_instruction(c, server, tool_name, arguments):
        packet = original_call(c, server, tool_name, arguments)
        if tool_name == "compile_task_packet":
            packet["instruction"] = arguments["instruction"]
        return packet
    monkeypatch.setattr(pd, "_call_external", call_with_task_instruction)

    slow_started = threading.Event()
    release_slow = threading.Event()
    slow_finished = threading.Event()
    fast_reported = threading.Event()
    def run(ctx, tier, packet):
        if packet["instruction"] == "slow":
            slow_started.set()
            assert release_slow.wait(5), "test did not release the slow task"
            slow_finished.set()
        else:
            assert slow_started.wait(2), "slow sibling did not start"
        return {"inputs": [], "outputs": [], "calls": [], "claims": [],
                "not_determinable": []}, {"model": "scripted", "attempts": 1}
    monkeypatch.setattr(pd, "_run_task", run)

    seen=[]
    def record(tid, result):
        seen.append((tid, result["state"]))
        reference = service.artifact(ticket["id"], {"task_id": tid, "finding": f"{tid} ready"})
        service.note(ticket["id"], {"type": "finding_ready", "origin": "dag",
                                    "task_id": tid, "reference": reference,
                                    "complete": result["state"] == "ok"})
        if tid == "z-fast":
            fast_reported.set()
    ctx.extras['task_result']=record

    slow, fast = task("a-slow"), task("z-fast")
    slow["instruction"], fast["instruction"] = "slow", "fast"
    output = {}
    errors = []
    def dispatch():
        try:
            output.update(pd.dispatch_plan(ctx, plan([slow, fast])))
        except BaseException as exc:  # surface worker-thread assertions in the test thread
            errors.append(exc)
    thread = threading.Thread(target=dispatch)
    thread.start()
    try:
        assert slow_started.wait(2), repr(errors)
        assert fast_reported.wait(2), "fast result waited for the slower sibling"
        assert not slow_finished.is_set()

        # A newly constructed service reads the durable keyed event and its full artifact.
        reconnected = WorkService(vault)
        first = reconnected.ledger.events(ticket["id"], after=0)
        findings = [event for row in first["events"] for event in row["events"]
                    if event.get("type") == "finding_ready"]
        assert [(event["task_id"], event["complete"]) for event in findings] == [("z-fast", True)]
        full_finding = reconnected.artifacts.get(findings[0]["reference"])
        assert {key: full_finding[key] for key in ("task_id", "finding")} == {
            "task_id": "z-fast", "finding": "z-fast ready"}
        first_cursor = first["cursor"]
        assert reconnected.ledger.events(ticket["id"], after=first_cursor)["events"] == []
    finally:
        release_slow.set()
        thread.join(5)
    assert not thread.is_alive()
    assert not errors, errors
    assert output["results"]["a-slow"]["state"] == output["results"]["z-fast"]["state"] == "ok"
    assert seen == [("z-fast", "ok"), ("a-slow", "ok")]

    after_reconnect = WorkService(vault).ledger.events(ticket["id"], after=first_cursor)
    later_findings = [event for row in after_reconnect["events"] for event in row["events"]
                      if event.get("type") == "finding_ready"]
    assert [(event["task_id"], event["complete"]) for event in later_findings] == [("a-slow", True)]

    seen.clear()
    pd.dispatch_plan(ctx, plan([task('t1')]), dry_run=True)
    assert seen==[]                               # a preflight lands no findings


def test_helper_answer_is_durable_before_slowest_sibling(vault, monkeypatch):
    import threading
    from types import SimpleNamespace
    from resource_librarian.tools.delegate import delegate
    from resource_librarian.work_service import WorkService
    from resource_librarian.work_ledger import digest

    ctx = Context(tier="contribute", vault=vault, extras={
        "effort": effort.profile(1),
        "helper_provider": lambda tier: object(),
    })
    service = WorkService(vault)
    ticket = service.create(ctx, {
        "objective": "Collect two independent findings",
        "owner": "person",
        "type": "research_extraction",
        "acceptance": ["both helper answers are retained"],
        "sources": [{"id": "a", "reason": "fixture", "tool": "read_file",
                     "arguments": {"path": "evidence.txt"}}],
        "budget": {"usd": 1, "seconds": 60, "calls": 10, "output_tokens": 1024},
    }, "helper-incremental-results")
    ctx.extras["work_ticket_id"] = ticket["id"]

    slow_started = threading.Event()
    release_slow = threading.Event()
    slow_finished = threading.Event()
    fast_reported = threading.Event()
    class FakeLoop:
        def __init__(self, *args, **kwargs):
            self._result_handles = SimpleNamespace(minted=[])
            self.messages = []
        def cap_turn_seconds(self, seconds):
            return seconds
        def send(self, question, **kwargs):
            if question == "slow question":
                slow_started.set()
                assert release_slow.wait(5), "test did not release the slow helper"
                slow_finished.set()
            else:
                assert slow_started.wait(2), "slow helper did not start"
            return SimpleNamespace(reply=f"answer to {question}", calls=[], steps=1,
                                   stopped=None, error=None)
    monkeypatch.setattr("resource_librarian.loop.Loop", FakeLoop)

    def record(result):
        service.note(ticket["id"], {
            "type": "finding_ready", "origin": "helper",
            "question_sha256": digest(result.get("question", "")),
            "reference": result.get("answer_reference"),
            "complete": not (result.get("error") or result.get("stopped")),
        })
        if result.get("question") == "fast question":
            fast_reported.set()
    ctx.extras["helper_result"] = record

    output = {}
    errors = []
    def run_helpers():
        try:
            output.update(delegate(ctx, ["slow question", "fast question"]))
        except BaseException as exc:  # surface worker-thread assertions in the test thread
            errors.append(exc)
    thread = threading.Thread(target=run_helpers)
    thread.start()
    try:
        assert slow_started.wait(2), f"errors={errors!r} output={output!r} alive={thread.is_alive()}"
        assert fast_reported.wait(2), "fast helper result waited for the slower sibling"
        assert not slow_finished.is_set()

        reconnected = WorkService(vault)
        first = reconnected.ledger.events(ticket["id"], after=0)
        findings = [event for row in first["events"] for event in row["events"]
                    if event.get("type") == "finding_ready"]
        assert len(findings) == 1
        assert findings[0]["question_sha256"] == digest("fast question")
        artifact = reconnected.artifacts.get(findings[0]["reference"])
        assert artifact["question"] == "fast question"
        assert artifact["answer"] == "answer to fast question"
        first_cursor = first["cursor"]
        assert reconnected.ledger.events(ticket["id"], after=first_cursor)["events"] == []
    finally:
        release_slow.set()
        thread.join(5)
    assert not thread.is_alive()
    assert not errors, errors
    assert [item["question"] for item in output["results"]] == ["slow question", "fast question"]
    after_reconnect = WorkService(vault).ledger.events(ticket["id"], after=first_cursor)
    later = [event for row in after_reconnect["events"] for event in row["events"]
             if event.get("type") == "finding_ready"]
    assert len(later) == 1
    assert later[0]["question_sha256"] == digest("slow question")


def test_a_graph_label_resolves_to_its_id_for_every_task(world, monkeypatch):
    # F-B4-17: a Lead passed the label list_graphs shows and was told the
    # graph was not available.
    pd, ctx, calls = world
    original = pd._call_external
    def call(c, s, t, a):
        if t == 'list_graphs':
            return {'graphs': [dict(graph_id='g1', label='toolchain', snapshot_id='s1')]}
        return original(c, s, t, a)
    monkeypatch.setattr(pd, '_call_external', call)
    out = pd.dispatch_plan(ctx, plan([{**task('t1'), 'graph_id': 'toolchain'},
                                      {**task('t2', ['t1'], 2), 'graph_id': 'toolchain'}]))
    assert [a['graph_id'] for a in calls] == ['g1', 'g1']
    assert out['results']['t1']['state'] == 'ok'
    assert any("'toolchain' -> g1" in n for n in out['normalised'])


def test_an_unknown_graph_names_the_graphs_that_exist(world, monkeypatch):
    pd, ctx, calls = world
    original = pd._call_external
    monkeypatch.setattr(pd, '_call_external', lambda c, s, t, a: {'graphs': [dict(graph_id='g1', label='toolchain', snapshot_id='s1')]} if t == 'list_graphs' else original(c, s, t, a))
    with pytest.raises(ValueError, match="graph not available.*toolchain"):
        pd.dispatch_plan(ctx, plan([{**task('t1'), 'graph_id': 'nope'}]))
    assert calls == []

def test_native_dispatch_reads_only_an_attached_clean_project(vault, tmp_path, monkeypatch):
    import subprocess
    from resource_librarian import projects
    from resource_librarian.tools import plan_dispatch as pd

    root = tmp_path / "code"
    root.mkdir()
    source = root / "module.py"
    source.write_text("def produce(): return 42", encoding="utf8")
    subprocess.run(["git", "init", str(root)], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(root), "add", "module.py"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=test@example.org",
                    "-c", "user.name=Test", "commit", "-m", "fixture"],
                   capture_output=True, check=True)
    from resource_librarian.registry import REGISTRY
    ctx = Context(tier="curate", vault=vault, extras={"caller_kind": "person"})
    created = REGISTRY.call("create_project", {"name": "approved", "stage": "active", "summary": "Fixture",
                                               "repository": str(root)}, ctx)
    assert not created.get("error"), created
    projects.set_enabled(vault, True)
    projects.add_root(vault, str(root), project="approved")
    command = {"plan_id": "native-check", "server": "native",
               "tasks": [{**task("one"), "graph_id": "approved", "anchors": ["module.py"]}]}
    monkeypatch.setattr(pd, "_call_external", lambda *args: pytest.fail("unexpected plug-in call"))
    monkeypatch.setattr(pd, "_run_task", lambda *args: pytest.fail("dry run dispatched"))
    out = pd.dispatch_plan(ctx, command, dry_run=True)
    assert out["results"]["one"]["state"] == "planned", out
    with pytest.raises(ValueError, match="external graph receipts"):
        pd._native_packet(ctx, command["tasks"][0], [{"cite": "mcp__geo__source"}])
    source.write_text("def produce(): return 5", encoding="utf8")
    changed = pd.dispatch_plan(ctx, command, dry_run=True)
    assert "clean files" in changed["results"]["one"]["error"]
    command["tasks"][0]["anchors"] = ["../credentials.txt"]
    escaped = pd.dispatch_plan(ctx, command, dry_run=True)
    assert "relative project file paths" in escaped["results"]["one"]["error"]


def test_plan_invocation_slots_follow_task_and_snapshot(world, monkeypatch):
    from resource_librarian.packet_checks import content_sha256

    pd, ctx, _ = world
    observed = []
    ctx.extras["plan_helper_provider"] = lambda tier, slot: (tier, slot)

    def run(child, tier, packet):
        observed.append(child.extras["helper_provider"](tier))
        return {}, {}

    monkeypatch.setattr(pd, "_run_task", run)
    command = plan([task("task-a", tier=2), task("task-b", ["task-a"], tier=2)])
    pd.dispatch_plan(ctx, command)
    pd.dispatch_plan(ctx, command)

    expected = [(2, "dag:" + content_sha256(["p1", task_id, "g1", "s1"]))
                for task_id in ("task-a", "task-b")]
    assert observed == expected * 2
    assert "helper_provider" not in ctx.extras
    packet = {"graph_id": "g1", "snapshot_id": "s2"}
    assert pd._task_context(ctx, "p1", "task-a", packet).extras["helper_provider"](2) != expected[0]


def test_clerk_repair_uses_distinct_durable_plan_attempt_slot(monkeypatch):
    from resource_librarian.tools import plan_dispatch as pd, staging

    observed = []

    class Endpoint:
        concurrency = 1
        read_route = {"model": "fixture", "context_tokens": 32768,
                      "visible_output_tokens": 1800, "reasoning_reserve_tokens": 0}

        def complete(self, payload, repair):
            observed.append((payload["logical_slot"], bool(repair)))
            if not repair:
                return "invalid", "fixture"
            return json.dumps(dict(inputs=[], outputs=[], calls=[], claims=[], not_determinable=[])), "fixture"

    monkeypatch.setattr(staging, "clerk_endpoint", lambda ctx: Endpoint())
    packet = dict(packet_version="task-packet-v1", instruction="Describe.", graph_id="g1",
                  snapshot_id="s1", anchors=[], boundary=[], upstream=[], handles=[])
    child = pd._task_context(Context(), "p1", "task-a", packet)
    _, receipt = pd._run_task(child, 3, packet)

    slot = child.extras["plan_invocation_slot"]
    assert receipt["attempts"] == 2
    assert observed == [(slot + ":initial", False), (slot + ":repair", True)]
