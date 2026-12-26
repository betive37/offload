// Loaded into omp on the server: replaces its tools by ones that work on the machine that sent the run (tools.py there).
import { mkdirSync, rmSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

const [port, word] = process.env.OFFLOAD_TOOLS!.split(" ");
delete process.env.OFFLOAD_TOOLS;
const cwd = process.env.OFFLOAD_CWD!;
let calls = 0;

async function ask(tool: string, args: unknown, signal?: AbortSignal) {
	try {
		const answer = await fetch(`http://127.0.0.1:${port}/`, { method: "POST", headers: { "x-word": word }, body: JSON.stringify([tool, args]), signal, timeout: false } as any);
		return await answer.json();
	} catch (error) {
		// Without the way back a model would work on with failing tools. The sender sees this end and starts again there.
		if (!signal?.aborted) process.kill(process.pid, "SIGKILL");
		throw error;
	}
}

export default function (pi: any) {
	const omp = pi.pi;
	const session = (cwd: string) => ({ cwd, settings: omp.settings, hasUI: false, getSessionFile: () => null, getSessionSpawns: () => null });
	const add = (name: string, description: string, parameters: any, execute: any) =>
		pi.registerTool({ name, label: name, description, parameters, execute: (_id: string, args: any, signal?: AbortSignal) => execute(args, signal) });

	for (const [name, Tool] of [["grep", omp.GrepTool], ["glob", omp.GlobTool], ["find", omp.FindTool]]) {
		const own = new Tool(session("/"));
		add(name, own.description, own.parameters, (args: any, signal: any) => ask(name, args, signal));
	}
	const own = new omp.ReadTool(session("/"));
	add("read", own.description, own.parameters, async (args: any, signal: any) => {
		const file = await ask("read", args, signal);
		if (file.data === undefined) return file;
		// Let omp's own tool read a copy that lies under the same path.
		const root = `${process.env.TMPDIR}/${calls++}`;
		const plain = (text: string) => text.replaceAll(root, "");
		try {
			mkdirSync(root + cwd, { recursive: true });
			mkdirSync(dirname(root + file.name), { recursive: true });
			writeFileSync(root + file.name, Buffer.from(file.data, "base64"));
			const path = /^[~/]/.test(args.path) ? root + file.name + file.rest : args.path;
			const result = await new omp.ReadTool(session(root + cwd)).execute("1", { path }, signal);
			return { ...result, content: result.content.map((c: any) => (c.text ? { ...c, text: plain(c.text) } : c)) };
		} catch (error: any) {
			throw new Error(plain(error.message));
		} finally {
			rmSync(root, { recursive: true, force: true });
		}
	});
	add("bash", `Run a command in bash on the machine this task is about.
Every call starts in the task's folder. Variables, functions and aliases of the call that ended last are taken over.
A command may take 300 seconds; \`timeout\` sets another limit in seconds (up to 3600; 0 for none). Its input is empty.
Long output is cut in the middle, and the path of a file with all of it is given.
A process left running with \`&\` goes on until the end of this run; send its output to a file.`,
		pi.zod.object({ command: pi.zod.string(), timeout: pi.zod.number().optional() }), (args: any, signal: any) => ask("bash", args, signal));
}
