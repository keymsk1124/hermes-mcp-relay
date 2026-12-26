"""Install this module in the relay environment to try the plugin API."""

from hermes_mcp_relay.plugins import Context, Plugin, Question, TextCheck


def length_check() -> TextCheck:
    def check(agent: str, text: str) -> str | None:
        if len(text) > 1000:
            return "Please shorten the request."
        return None

    return check


class ExampleInbox:
    """In-memory demo. A real source should atomically close questions in its store."""

    prefix = "review-"
    checked = True

    def __init__(self):
        self.answers: dict[str, str] = {}

    def questions(self):
        if "review-1" not in self.answers:
            yield Question("review-1", "Draft format", "Short or detailed?")

    def answer(self, id: str, answer: str) -> None:
        if id != "review-1" or id in self.answers:
            raise ValueError()
        self.answers[id] = answer


def create(ctx: Context) -> Plugin:
    return Plugin(
        name="relay_extensions",
        checks=[length_check()],
        inboxes=[ExampleInbox()],
    )
