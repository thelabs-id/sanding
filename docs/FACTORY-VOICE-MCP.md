# Factory voice and Sanding MCP experiment

**Planned R0 experiment.** The owner confirmed that the paired K151 shows a WebSocket access point address in StackChan World and that its status is Offline. A Sanding tool connection and invocation are still pending.

## Scope

Keep the working K151 on factory firmware and its existing StackChan World pairing. XiaoZhi handles wake and touch conversations through the factory setup. A connector on the Sanding VPS opens an outbound WSS session to the vendor access point and makes one read-only Sanding tool available during those conversations. The robot and the connector can run with the owner's PC off. The test requires no firmware flash, NVS edit, or inbound port for the connector.

Use a synthetic reminder with a short, changing fixture label. Sanding selects the fixture and logs the tool outcome on the VPS. The factory agent decides when to call the tool and speaks the result. This tests whether the owner can retrieve a VPS value by voice. Sanding-owned conversational identity, access to factory conversation history, and Sanding-initiated robot speech need separate evidence. The R1 requirements for identity and reminder delivery remain in force.

## Bring the access point online

1. On the paired device's account in **StackChan World → Settings → MCP**, locate the **Access point address**. The `wss://` URL contains a credential. Copy it into the private VPS service environment as `MCP_ENDPOINT`. Keep it out of chat, Git, screenshots, and command history. Keep the current robot pairing.
2. Use an isolated environment on the VPS and the pinned XiaoZhi connector referenced in its quickstart. Start the connector with a single local MCP server whose only tool is `sanding_next_reminder`. The unimplemented Sanding tool is the intended end-to-end experiment. The upstream calculator can verify connectivity separately if needed. [XiaoZhi MCP quickstart](https://docs.xiaozhi.me/en/mcp/quickstart.html)
3. Keep the connector running and refresh the MCP status in StackChan World. Verify that the connector establishes WSS and the app lists the Sanding tool before trying a spoken call. If the app stays offline, check that the VPS process is running, the endpoint is for the paired agent, and the VPS can reach the vendor over WSS. Inspect sanitized logs for TLS or authorization failures.

The connector's argument is the local MCP script path. The service environment supplies the vendor URL.

```sh
python mcp_pipe.py /path/to/sanding_next_reminder.py
```

The script path is illustrative and the tool has yet to be implemented. Follow the quickstart for the pinned connector and dependencies. The address supplied by StackChan World is distinct from Sanding's `/xiaozhi/v1/` device voice endpoint. [StackChan World setup walkthrough](https://blog.rpine.net/en/posts/stackchan-mcp-notion)

## Verify the tool call

- Before the run, record the languages, number of attempts per language, success criteria, and acceptable connector recovery time. Start with a few calls in English and Indonesian and retain counts of attempts, timeouts, and wrong answers.
- Ask explicitly for the next **Sanding test reminder**. Change the synthetic label on the VPS before another turn. A passing turn has one invocation in the VPS audit log and a spoken result that identifies the current label. An unrelated question should leave the audit log unchanged. Use the Sanding tool for this exercise and leave the vendor's reminder feature out of the test.
- Stop and restart the connector. Verify the app reflects disconnection or tool unavailability, the robot fails clearly for a request during the outage, and a fresh tool call succeeds after reconnection. Check the available credential disable or rotation controls. Keep a separate rollback path for the connector service. Stopping it leaves the existing factory setup available for ordinary conversations, subject to vendor availability.
- Record the tool name, timestamps, result, and which argument or metadata fields the vendor sends. Use synthetic values and redact credentials and identifiers. Review the vendor's applicable terms, processing location, and retention before approving personal or company data for this route. [Sanding trust boundaries](SECURITY.md)

## Compare voice and decide what to build next

Measure ordinary factory voice separately from turns that call the VPS. Use the same prompts, network, device, and timing method when comparing against the direct Sanding voice bench. Record tap-to-feedback and end-of-speech-to-first-substantive-audio separately. Include failures in task-success counts and report the sample size beside any latency percentiles. [R0 voice measurements](R0-HARDWARE-FEASIBILITY.md#bilingual-voice-observations)

Use the test to decide whether factory voice is suitable for a personal pilot. Validate an authorized path for unsolicited Sanding reminders or obtain the owner's explicit approval for a console-only limitation before changing the R1 delivery gate. If the factory route cannot meet identity, privacy, or delivery needs, use the direct VPS bench to test alternatives such as streaming. The current batch implementation and the owner's qualitative speed comparison leave the production voice route open.
