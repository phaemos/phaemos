import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";
import worker from "../src/index.ts";
import {
  CHANNEL,
  GUILD,
  WEBHOOK,
  assertSafeMessage,
  command,
  content,
  id,
  json,
  makeEnv,
  signBody,
  str,
} from "./helpers.ts";

// these tests go through src/index.ts, the module Cloudflare loads once per isolate. the limits only hold
// if that module builds one app and keeps it between requests, so a fresh app per request must fail here.

const TICKETS = ["https://discord.com", "api", "webhooks", "2", "tickets-entry-test-only"].join("/");
const env = makeEnv({ TICKETS_WEBHOOK_URL: TICKETS });
const kind = content.ticket_kinds[0]?.key ?? "";

const realFetch = globalThis.fetch;
let posted: string[] = [];

beforeEach(() => {
  posted = [];
  // the entry module calls the global fetch for every outside request, so the stub sees them all
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    posted.push(String(input instanceof Request ? input.url : input));
    return json({ id: "1" });
  }) as typeof fetch;
});

afterEach(() => {
  globalThis.fetch = realFetch;
});

async function send(interaction: unknown): Promise<string> {
  const body = JSON.stringify(interaction);
  const timestamp = String(Math.floor(Date.now() / 1000));
  const request = new Request("https://worker.example/interactions", {
    method: "POST",
    headers: {
      "x-signature-ed25519": signBody(timestamp, body),
      "x-signature-timestamp": timestamp,
      "content-type": "application/json",
    },
    body,
  });
  const pending: Promise<unknown>[] = [];
  const res = await worker.fetch(request, env, { waitUntil: (p: Promise<unknown>) => pending.push(p) });
  await Promise.all(pending);
  assert.equal(res.status, 200);
  const reply = (await res.json()) as { data: { content: string } };
  assertSafeMessage(reply.data);
  return reply.data.content;
}

function ticketForm(subject: string, user: string, interaction: string) {
  return {
    id: interaction,
    type: 5,
    application_id: id(3),
    token: "t".repeat(40),
    guild_id: GUILD,
    channel_id: CHANNEL,
    member: { permissions: "311452355648", roles: [], user: { id: user } },
    data: {
      custom_id: `t|${kind}`,
      components: [
        { type: 18, component: { type: 4, custom_id: "subject", value: subject } },
        { type: 18, component: { type: 4, custom_id: "details", value: "Details" } },
      ],
    },
  };
}

const reports = () => posted.filter((url) => url.startsWith(WEBHOOK));
const tickets = () => posted.filter((url) => url.startsWith(TICKETS));

test("entry: the report limit holds across requests that reach the same isolate", async () => {
  // a member of its own, so no other test in this file shares the list entry
  const member = id(40);
  assert.ok(
    (await send(command("report", [str("details", "one")], { user: member }))).startsWith("Thank you."),
  );
  assert.ok(
    (await send(command("report", [str("details", "two")], { user: member }))).startsWith("Please wait"),
  );
  assert.equal(reports().length, 1);
});

test("entry: the ticket limit and the redelivery check hold across requests in one isolate", async () => {
  const member = id(41);
  const interaction = id(93);
  assert.ok((await send(ticketForm("One", member, interaction))).startsWith("Thank you"));
  // the same form delivered again gets the same answer and is not posted again. the answer is the
  // thank-you text, not the ten minute message, so this is the redelivery check and not the limit
  assert.ok((await send(ticketForm("One", member, interaction))).startsWith("Thank you"));
  assert.equal(tickets().length, 1);
  // a new form from the same member inside ten minutes is held back
  assert.ok((await send(ticketForm("Two", member, id(94)))).startsWith("Please wait ten minutes"));
  assert.equal(tickets().length, 1);
});
