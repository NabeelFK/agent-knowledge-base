"""Scripted model replies for tests that list the answers of one extraction in order."""

from akb.intelligence.evidence import INSIGHT_SCHEMA

EMPTY_INSIGHT = {
    "title": "",
    "overview": {"text": "", "evidence": []},
    "takeaways": [],
    "applications": [],
    "suggestions": [],
    "tags": [],
}


def insight(**fields) -> dict:
    return {**EMPTY_INSIGHT, **fields}


def replies(answers: list):
    """Answer each request with the next listed reply.

    A synthesis request takes the next reply only when it is a synthesis answer. Otherwise it
    gets an empty one, so tests about other stages need not list it.
    """
    queue = list(answers)

    def chat(*args, **kwargs):
        schema = args[2] if len(args) > 2 else kwargs.get("schema")
        if schema == INSIGHT_SCHEMA and not (
            queue and isinstance(queue[0], dict) and "takeaways" in queue[0]
        ):
            return dict(EMPTY_INSIGHT)
        if not queue:
            raise StopIteration
        answer = queue.pop(0)
        if isinstance(answer, BaseException) or (
            isinstance(answer, type) and issubclass(answer, BaseException)
        ):
            raise answer
        return answer

    return chat
