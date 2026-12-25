// Loaded into omp on the server: tells the sender every tool call before it runs, and keeps files out of /tmp, which
// jobs there share and nobody cleans.
import { writeSync } from "node:fs";

const tell = (value: unknown) => writeSync(1, `\0call ${JSON.stringify(value)}\n`);

export default function (pi: any) {
	tell({});
	process.env.OFFLOAD_TELL = `/proc/${process.pid}/fd/1`;
	pi.on("tool_call", (event: any) => {
		tell(event.input);
		if (/(?<![\w.\/-])\/tmp(?![\w.-])/.test(Object.values(event.input).map(String).join("\n")))
			return { block: true, reason: `Use ${process.env.TMPDIR} instead of /tmp on this machine. To search for that text, write it as /[t]mp.` };
	});
}
