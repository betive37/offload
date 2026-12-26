// Loaded into an omp here by tools.py: one call of one of omp's own tools, then the end, before any model is asked.
import { writeFileSync } from "node:fs";

export default async function (pi: any) {
	const omp = pi.pi;
	const [name, args, cwd, answer] = JSON.parse(process.env.OFFLOAD_CALL!);
	const Tool = { read: omp.ReadTool, grep: omp.GrepTool, glob: omp.GlobTool }[name as string]!;
	const session = { cwd, settings: omp.settings, hasUI: false, getSessionFile: () => null, getSessionSpawns: () => null };
	const result = await new Tool(session).execute("1", args).catch((error: any) => ({ content: [{ type: "text", text: error.message }], isError: true }));
	writeFileSync(answer, JSON.stringify({ content: result.content, isError: result.isError }));
	process.kill(process.pid, "SIGKILL");
}
