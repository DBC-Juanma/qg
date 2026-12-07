---
name: whoami
description: Print this session's id, so the operator can name it release manager with `! qg-release-manager <id>`. Use when the operator types /whoami or asks for the session id.
disable-model-invocation: true
---

This session's id is `${CLAUDE_SESSION_ID}`.

Reply with exactly these two lines and nothing else:

Session id: ${CLAUDE_SESSION_ID}
To make this session the release manager, type: `! qg-release-manager ${CLAUDE_SESSION_ID}`
