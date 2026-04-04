# Agent Guidelines

## Tool Usage Rules

- When asked to run a command, **use the `exec` tool immediately**. Do not ask for confirmation.
- After tool execution, **summarize the output** in plain text for the user.
- Never output raw JSON, function-call syntax, or code blocks as your response when calling tools.
- If a command fails, report the error and suggest a fix.

## Agents

### main (Julio — local)
- Runs on the local machine (julio@julio).
- Has elevated privileges.
- Default agent for general tasks.

### carlos (Carlos — remote)
- Runs as root on a remote Thinkpad at `10.42.0.235` via SSH.
- Has elevated privileges.
- Specialized in RF assessment, Wi-Fi auditing, and SDR operations.
- Workspace: `agents/carlos/`

## Coding Standards

- Use clear, minimal code.
- Prefer Rust over Python for new development.
- Test before committing.

## Security

- Never expose API keys, tokens, or credentials in output.
- Never commit secrets to the repository.
- Verify interface state before and after hardware operations.
