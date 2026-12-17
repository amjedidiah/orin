from conftest import FakeGateway, route_json

from orin.gateway import ProviderError
from orin.registry import MUSE_IMAGE, MUSE_SPARK, MUSE_SPARK_OPEN
from orin.router import AgentOption, RoleOption, route, schema

ALL = [MUSE_SPARK, MUSE_SPARK_OPEN, MUSE_IMAGE]


async def test_valid_decision_is_used(gateway: FakeGateway):
    gateway.route_reply = route_json(
        MUSE_SPARK_OPEN, [(MUSE_SPARK_OPEN, "summarize")], "short task"
    )

    decision = await route(gateway, "summarize this", "", ALL)

    assert decision.target == MUSE_SPARK_OPEN
    assert decision.reason == "short task"
    assert decision.routed_by == "router"


async def test_image_plan_with_prompt_writer_is_valid(gateway: FakeGateway):
    gateway.route_reply = route_json(
        MUSE_IMAGE, [(MUSE_SPARK, "write a prompt"), (MUSE_IMAGE, "draw it")]
    )

    decision = await route(gateway, "make a banner", "", ALL)

    assert [step.target for step in decision.steps] == [MUSE_SPARK, MUSE_IMAGE]


async def test_image_model_first_falls_back_to_default(gateway: FakeGateway):
    gateway.route_reply = route_json(MUSE_IMAGE, [(MUSE_IMAGE, "draw")])

    decision = await route(gateway, "make a banner", "", ALL)

    assert decision.routed_by == "default"
    assert decision.target == MUSE_SPARK


async def test_unavailable_target_falls_back_to_default(gateway: FakeGateway):
    gateway.route_reply = route_json(MUSE_SPARK_OPEN, [(MUSE_SPARK_OPEN, "answer")])

    decision = await route(gateway, "hi", "", [MUSE_SPARK])

    assert decision.routed_by == "default"


async def test_router_outage_falls_back_to_default(gateway: FakeGateway):
    gateway.route_reply = ProviderError("rate_limited", "HTTP 429", 429)

    decision = await route(gateway, "hi", "", ALL)

    assert decision.routed_by == "default"
    assert decision.steps[0].instruction == "hi"
    assert "unavailable" in decision.reason


async def test_unreadable_answer_falls_back_to_default(gateway: FakeGateway):
    gateway.route_reply = "not json"

    decision = await route(gateway, "hi", "", ALL)

    assert decision.routed_by == "default"


async def test_context_reaches_the_router(gateway: FakeGateway):
    await route(gateway, "when is my launch?", "User: launch is Friday", ALL)

    assert "launch is Friday" in gateway.route_prompts[0]


def test_schema_only_allows_the_given_targets():
    targets = schema([MUSE_SPARK])["properties"]["target"]

    assert targets["enum"] == [MUSE_SPARK]


CODEX = AgentOption("codex", "Codex", ("edit code in your repositories",))


async def test_an_agent_can_take_a_one_step_task(gateway: FakeGateway):
    gateway.route_reply = route_json("agent:codex", [("agent:codex", "fix the test")])

    decision = await route(gateway, "fix the test", "", ALL, [CODEX])

    assert (decision.target, decision.routed_by) == ("agent:codex", "router")


async def test_an_agent_in_a_multi_step_plan_falls_back_to_default(gateway: FakeGateway):
    gateway.route_reply = route_json(
        "agent:codex", [(MUSE_SPARK, "plan it"), ("agent:codex", "fix the test")]
    )

    decision = await route(gateway, "fix the test", "", ALL, [CODEX])

    assert (decision.target, decision.routed_by) == (MUSE_SPARK, "default")


async def test_only_offered_agents_are_valid(gateway: FakeGateway):
    gateway.route_reply = route_json("agent:claude", [("agent:claude", "fix the test")])

    decision = await route(gateway, "fix the test", "", ALL, [CODEX])

    assert decision.routed_by == "default"


async def test_an_agent_target_with_model_steps_falls_back_to_default(gateway: FakeGateway):
    gateway.route_reply = route_json("agent:codex", [(MUSE_SPARK, "a"), (MUSE_SPARK, "b")])

    decision = await route(gateway, "fix the test", "", ALL, [CODEX])

    assert decision.routed_by == "default"


async def test_a_role_can_take_a_one_step_task(gateway: FakeGateway):
    coding = RoleOption("coding", "Changes code", ("Codex", "Claude"))
    gateway.route_reply = route_json("role:coding", [("role:coding", "fix the test")])

    decision = await route(gateway, "fix the test", "", ALL, [coding])

    assert (decision.target, decision.routed_by) == ("role:coding", "router")
    assert coding.line() == "- role:coding (Codex, Claude): Changes code"


async def test_a_role_in_a_multi_step_plan_falls_back_to_default(gateway: FakeGateway):
    coding = RoleOption("coding", "", ("Codex",))
    gateway.route_reply = route_json(
        "role:coding", [(MUSE_SPARK, "plan it"), ("role:coding", "fix the test")]
    )

    decision = await route(gateway, "fix the test", "", ALL, [coding])

    assert decision.routed_by == "default"
    assert coding.line() == "- role:coding (Codex): coding work"
