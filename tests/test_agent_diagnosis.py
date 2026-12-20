import pytest
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from main import build_graph


@pytest.mark.integration
def test_graph_diagnosis_and_interrupt():
    builder = build_graph()
    graph = builder.compile(checkpointer=MemorySaver())

    thread_id = "test-diagnostic-incident-101"
    config = {"configurable": {"thread_id": thread_id}}

    alert_msg = HumanMessage(
        content=(
            "Alertmanager Alert: 'HighCPU' fired for container 'target_app'. "
            "Annotations: CPU usage exceeded 85%. Please investigate root cause and propose remediation."
        )
    )
    initial_state = {
        "messages": [alert_msg],
        "alert_summary": "HighCPU on target_app",
        "target_container": "target_app",
    }

    for _ in graph.stream(initial_state, config=config):
        pass

    state = graph.get_state(config)
    assert state.tasks and state.tasks[0].interrupts
    assert state.values.get("diagnosis_reasoning")
    assert state.values.get("proposed_action")
    assert state.values.get("approval_dispatched") is True

    for _ in graph.stream(Command(resume={"action": "approve", "user_id": "integration-test"}), config=config):
        pass

    final_state = graph.get_state(config)
    assert "Remediation executed successfully" in (final_state.values.get("remediation_status") or "")
