# Factory voice and Sanding MCP experiment

**Result (2026-12-11):** Passed for English tool calls. The VPS connector came online, XiaoZhi discovered `sanding_next_reminder`, and five logged invocations each returned the current synthetic label, which the robot spoke. One stale answer occurred before the tool description stated that the value changes. The Indonesian request returned an English reply. The owner selected this route for the R1 pilot ([ADR 0001](adr/0001-pilot-voice-route.md)). See [Results](#results-2026-12-11).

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

## VPS deployment

The connector runs as `sanding-mcp.service` under the unprivileged `sanding` user. It executes the upstream `mcp_pipe.py` from commit `c537f71` of the XiaoZhi MCP bridge example, with [`r0/sanding_next_reminder.py`](../r0/sanding_next_reminder.py) as its only server. The tool takes no parameters. Its working directory has no `.env`, so the bridge cannot load unrelated secrets. `MCP_ENDPOINT` lives in a root-owned service environment file readable only by the service group. The dependencies are `mcp` 1.x, `websockets` and `python-dotenv`. `mcp` 2.x renamed the FastMCP API that the tool uses.

The tool reads a synthetic fixture from `/etc/sanding/mcp-fixture.json`. Run `sanding_next_reminder.py --new-label` to write a fresh speakable label. Each discovery, invocation, rejected tool name and error appends one JSON line to `/var/lib/sanding-mcp/audit.jsonl`. The line records the time, event, the names of any received argument fields, and the returned label. It never contains argument values, transcripts or the endpoint. The journal and audit log were checked for the endpoint host and scheme with zero matches.

## Results (2026-12-11)

| Time (UTC) | VPS label | Invocation logged | Robot said | Conversation | Result |
|---|---|---|---|---|---|
| 07:28:07 | – | Discovery only | – | – | Connector online and tool listed |
| 07:29:24 | silver lantern | Yes, no arguments | silver lantern | New | Pass |
| ~07:31 | yellow compass | No | silver lantern | Same | Stale. The agent reused its earlier answer |
| 07:32:38 | yellow compass | Yes, no arguments | yellow compass | New, after the description change | Pass |
| 07:43:08 | silver violin | Yes, no arguments | silver violin | Owner-reported | Pass |
| 07:43:55 | red lantern | Yes, no arguments | red lantern | Same as the previous turn | Pass |
| 07:45:21 | purple bicycle | Yes, no arguments | purple bicycle, in English | Indonesian request | Tool pass. Indonesian reply failed |

After the first stale answer, the tool description was changed to state that the value changes and must be fetched again for every request. The connector was restarted to trigger rediscovery. All subsequent label changes produced a fresh invocation, including within one conversation. XiaoZhi sent no argument fields. Between 07:35 and 07:43 the owner reported that the robot did not hear requests. The connector stayed connected and logged no calls during that interval, so the fault lay on the device-to-vendor path.

Not yet tested: an unrelated prompt producing no invocation, behavior during a connector outage, a plain Indonesian question without the tool, and timed latency. The Indonesian failure may come from the factory agent's language setting or from the English tool result.

