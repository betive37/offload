// Only the offload gateway loads this extension. pi-native puts the *whole*
// answer so far in each delta, before compression. Batch adjacent fragments,
// not messages: the built-in adapters still own requests, retries and usage.
import { AssistantMessageEventStream, getBundledModels, stream, type Api, type AssistantMessageEvent, type Model } from '@oh-my-pi/pi-ai';
import { streamAnthropic, streamOpenAICodexResponses } from '@oh-my-pi/pi-ai/providers/register-builtins';
import type { ExtensionAPI } from '@oh-my-pi/pi-coding-agent';
import { writeSync } from 'node:fs';

function grouped(source: AssistantMessageEventStream) {
	const output = new AssistantMessageEventStream();
	output.forwardLocalWorkFrom(source);
	let pending: Extract<AssistantMessageEvent, { delta: string }> | undefined;
	let timer: NodeJS.Timeout | undefined;
	function flush() {
		clearTimeout(timer);
		if (pending) output.push(pending);
		pending = undefined;
	}
	async function pump() {
		let first = true;
		for await (const event of source) {
			if (pending && (pending.type !== event.type || pending.contentIndex !== event.contentIndex)) flush();
			if (!('delta' in event) || first) {
				if ('delta' in event) first = false;
				output.push(event);
			} else if (pending) {
				pending.delta += event.delta;
				pending.partial = event.partial;
			} else {
				pending = { ...event };
				timer = setTimeout(flush, 500);
			}
			if (pending && pending.delta.length >= 4096) flush();
		}
		flush();
		output.end(await source.result());
	}
	pump().catch(error => {
		flush();
		output.fail(error);
	});
	return output;
}

class UnsupportedAdapter extends Error {}

function requireAdapter<T extends Api>(model: Model, api: T): asserts model is Model<T> {
	if (model.api !== api) throw new UnsupportedAdapter(model.api);
}

// omp can skip a rejected provider and still serve. Check the live registry
// after startup, not the trial registry. An unknown API has no network path.
function registered(provider: 'anthropic' | 'openai-codex') {
	const model: Model = { ...getBundledModels(provider)[0], provider, api: 'offload-check', baseUrl: 'http://127.0.0.1:1' };
	try {
		stream(model, { messages: [] }, { apiKey: 'offline' });
	} catch (error) {
		return error instanceof UnsupportedAdapter;
	}
	return false;
}

export default function gateway(pi: ExtensionAPI) {
	if (typeof streamAnthropic !== 'function' || typeof streamOpenAICodexResponses !== 'function') {
		throw new UnsupportedAdapter('missing built-in stream adapter');
	}
	pi.registerProvider('anthropic', {
		stream(model, context, options) {
			requireAdapter(model, 'anthropic-messages');
			return grouped(streamAnthropic(model, context, {
				...options, isOAuth: 'isOAuth' in options && typeof options.isOAuth === 'boolean' ? options.isOAuth : model.isOAuth,
			}));
		},
	});
	pi.registerProvider('openai-codex', {
		stream(model, context, options) {
			requireAdapter(model, 'openai-codex-responses');
			return grouped(streamOpenAICodexResponses(model, context, options));
		},
	});
	Bun.stdin.text().then(() => {
		const ready = registered('anthropic') && registered('openai-codex');
		writeSync(Number(process.env.OFFLOAD_READY_FD), ready ? '1' : '0');
	});
}
