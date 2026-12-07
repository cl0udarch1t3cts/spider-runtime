import { NextResponse } from "next/server";

const EXECUTOR_API_URL = (
  process.env.EXECUTOR_API_URL ?? "http://127.0.0.1:8000"
).replace(/\/$/, "");

export const dynamic = "force-dynamic";

async function forward(method: "POST" | "DELETE", entryId: string, body?: unknown) {
  try {
    const response = await fetch(
      `${EXECUTOR_API_URL}/api/v1/entries/${encodeURIComponent(entryId)}/quarantine`,
      {
        method,
        headers: body === undefined ? undefined : { "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
        cache: "no-store",
        signal: AbortSignal.timeout(10_000),
      },
    );
    return NextResponse.json(await response.json().catch(() => ({})), {
      status: response.status,
    });
  } catch (exc) {
    return NextResponse.json({ error: String(exc) }, { status: 502 });
  }
}

// Quarantine an entry: no Doctor claims, automatic repairs or sweeps.
export async function POST(
  request: Request,
  { params }: { params: Promise<{ entryId: string }> },
) {
  const { entryId } = await params;
  const body = (await request.json().catch(() => ({}))) as { reason?: unknown };
  const reason = typeof body.reason === "string" ? body.reason.slice(0, 500) : undefined;
  return forward("POST", entryId, reason ? { reason } : {});
}

// Release it again.
export async function DELETE(
  _request: Request,
  { params }: { params: Promise<{ entryId: string }> },
) {
  const { entryId } = await params;
  return forward("DELETE", entryId);
}
