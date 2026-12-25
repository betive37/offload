// Loaded into omp on the server: tells the sender every tool call before it runs, and keeps files out of /tmp, which
// jobs there share and nobody cleans.
import { readFileSync, watch, writeSync } from "node:fs";

const tell = (value: unknown) => writeSync(1, `\0call ${JSON.stringify(value)}\n`);

export default function (pi: any) {
	// The stand-ins for programs that only work at home (REPORT in omp.py) write their name here.
	const needs = process.env.OFFLOAD_NEEDS!;
	watch(needs, () => writeSync(1, `\0needs ${readFileSync(needs, "utf8").split("\n")[0]}\n`)).unref();
	pi.on("tool_call", (event: any) => {
		tell(event.input);
		if (/(?<![\w.\/-])\/tmp(?![\w.-])/.test(Object.values(event.input).map(String).join("\n")))
			return { block: true, reason: `Use ${process.env.TMPDIR} instead of /tmp on this machine. To search for that text, write it as /[t]mp.` };
	});
	tell({}); // last: without everything above the run does not count as watched
}
