"""Run a compatibility case and print the durable report."""

import os

from llm_lab.models import RunRequest, SessionCreate
from llm_lab.sdk import Client


def main() -> None:
    with Client("http://localhost:8000", token=os.environ["LAB_API_KEY"]) as client:
        session = client.create_session(SessionCreate(metadata={"purpose": "example"}))
        print("Session", client.session(session.id).id)
        report = client.run(RunRequest(cases=["chat-openai.text"]))
        print(client.report_markdown(report.id))


if __name__ == "__main__":
    main()
