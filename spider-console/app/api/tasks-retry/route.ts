import { NextResponse } from "next/server";
import { retryDoctorTasks } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(request: Request) {
  const selection = await request.json().catch(() => null);
  if (selection === null || typeof selection !== "object") {
    return NextResponse.json({ error: "expected a JSON selection" }, { status: 400 });
  }
  try {
    const result = await retryDoctorTasks(selection);
    return NextResponse.json(result.body ?? {}, { status: result.status });
  } catch (exc) {
    return NextResponse.json({ error: String(exc) }, { status: 502 });
  }
}
