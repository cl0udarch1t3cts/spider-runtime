import { NextResponse } from "next/server";
import { fetchBrokerModels, fetchModelPolicy, writeModelPolicy } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET() {
  try {
    const [policy, broker] = await Promise.all([fetchModelPolicy(), fetchBrokerModels()]);
    return NextResponse.json({ policy, broker });
  } catch (exc) {
    return NextResponse.json({ error: String(exc) }, { status: 502 });
  }
}

export async function PUT(request: Request) {
  const policy = await request.json().catch(() => null);
  if (policy === null || typeof policy !== "object") {
    return NextResponse.json({ error: "send the policy as a JSON object" }, { status: 400 });
  }
  try {
    const result = await writeModelPolicy("PUT", policy);
    return NextResponse.json(result.body ?? {}, { status: result.status });
  } catch (exc) {
    return NextResponse.json({ error: String(exc) }, { status: 502 });
  }
}

export async function DELETE() {
  try {
    const result = await writeModelPolicy("DELETE");
    return NextResponse.json(result.body ?? {}, { status: result.status });
  } catch (exc) {
    return NextResponse.json({ error: String(exc) }, { status: 502 });
  }
}
