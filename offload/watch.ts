// Loaded into omp on the server: tells the sender every tool call before it runs, and keeps files out of /tmp, which
// jobs there share and nobody cleans.
import { writeSync } from "node:fs";

const tell = (value: unknown) => writeSync(1, `\0call ${JSON.stringify(value)}\n`);

export default function (pi: any) {
	tell({});
	pi.on("tool_call", (event: any) => {
		tell(event.input);
		if (/(?<![\w.\/-])\/tmp(?![\w.-])/.test(JSON.stringify(event.input)))
			return { block: true, reason: `Use ${process.env.TMPDIR} instead of /tmp on this machine. To search for that text, write it as /[t]mp.` };
	});
}
