// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
// Parses a `pdf_anchor` widget param: "<doc>#page=<n>&box=<x0>,<top>,<x1>,<bottom>"
// (PDF points, top-left origin, the same convention as citation quote boxes).

export type PdfAnchorBox = {
  page: number;
  x0: number;
  top: number;
  x1: number;
  bottom: number;
  text: string;
};

export type PdfAnchor = { key: string; page: number; boxes: PdfAnchorBox[] };

export function parsePdfAnchor(value: unknown): PdfAnchor | null {
  if (typeof value !== "string") return null;
  const hash = value.indexOf("#");
  if (hash < 0) return null;
  const params = new URLSearchParams(value.slice(hash + 1));
  const page = Number.parseInt(params.get("page") ?? "", 10);
  if (!Number.isFinite(page) || page < 1) return null;
  const nums = (params.get("box") ?? "").split(",").map(Number);
  const boxes =
    nums.length === 4 && nums.every(Number.isFinite)
      ? [{ page, x0: nums[0], top: nums[1], x1: nums[2], bottom: nums[3], text: "" }]
      : [];
  return { key: value, page, boxes };
}
