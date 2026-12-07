import { NextResponse } from "next/server";
import { requestEntryDoctor } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(
  _request: Request,
  { params }: { params: Promise<{ entryId: string }> },
) {
  const { entryId } = await params;
  try {
    const result = await requestEntryDoctor(entryId);
    return NextResponse.json(result.body ?? {}, { status: result.status });
  } catch (exc) {
    return NextResponse.json({ error: String(exc) }, { status: 502 });
  }
}
