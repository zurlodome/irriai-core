import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { ProviderModelResult } from '../../src/agents/providers';
import {
	classifyProjectScope,
	hasProjectScopeGuard,
	OUTSIDE_PROJECT_SCOPE,
	UNCLEAR_PROJECT_SCOPE,
} from '../../src/services/project-scope-guard';
import type { UIMessage } from '../../src/types/chat';

const mocks = vi.hoisted(() => ({
	generateText: vi.fn(),
	resolveProviderModel: vi.fn(),
	disableModelReasoning: vi.fn(),
}));

vi.mock('ai', async (importOriginal) => ({
	...(await importOriginal<typeof import('ai')>()),
	generateText: mocks.generateText,
}));
vi.mock('../../src/agents/providers', () => ({ disableModelReasoning: mocks.disableModelReasoning }));
vi.mock('../../src/agents/telemetry', () => ({ llmTelemetry: vi.fn(() => ({})) }));
vi.mock('../../src/utils/logger', () => ({ logger: { warn: vi.fn() } }));
vi.mock('../../src/utils/llm', () => ({ resolveProviderModel: mocks.resolveProviderModel }));
vi.mock('../../src/utils/ai', () => ({
	extractLastTextFromMessage: (message: UIMessage) =>
		message.parts
			.filter((part) => part.type === 'text')
			.map((part) => part.text)
			.join('\n'),
}));

const fallback = {
	selection: { provider: 'openai', modelId: 'fallback' } as const,
	config: { model: { modelId: 'fallback' }, providerOptions: {} } as ProviderModelResult,
};

const rules = `# Project rules
| Richiesta | File | Ambito |
| Telemetria senshistory | senshistory_agent_rules.md | Read-only |
| Esecuzioni proghistory | proghistory_agent_rules.md | Read-only |
| Wiki PanAgri/IrriFarm/IRRIGO | wiki_agent_rules.md | Documentazione |
| Fuori da questi ambiti                  | Nessuna query | Comunica il limite |
`;

const message = (role: UIMessage['role'], text: string): UIMessage => ({
	id: crypto.randomUUID(),
	role,
	parts: [{ type: 'text', text }],
});

describe('project scope guard activation', () => {
	it.each([
		'| Fuori da questi ambiti | Nessuna ricerca | Comunica il limite |',
		'| Fuori da questi ambiti                         | Nessuna ricerca | Comunica il limite |',
		'\r\n\t|\tFuori da questi ambiti\t| Nessuna ricerca | Comunica il limite |\r\n',
	])('accepts a scope routing row regardless of table alignment', (row) => {
		expect(hasProjectScopeGuard(row)).toBe(true);
	});
	it.each([undefined, '', '# General project rules', 'The phrase Fuori da questi ambiti is not an opt-in row.'])(
		'does not enable the guard without an explicit routing row',
		(value) => {
			expect(hasProjectScopeGuard(value)).toBe(false);
		},
	);
});

describe('project scope classification', () => {
	beforeEach(() => {
		vi.clearAllMocks();
		mocks.resolveProviderModel.mockResolvedValue({ model: { modelId: 'gpt-6-luna' } });
		mocks.disableModelReasoning.mockReturnValue({ model: { modelId: 'gpt-6-luna' } });
		mocks.generateText.mockResolvedValue({ output: { scope: 'inside', question: null } });
	});

	it.each(['chi sei', ' Cosa sai fare?! ', 'di cosa ti occupi.'])(
		'keeps identity questions local: %s',
		async (text) => {
			expect(await classifyProjectScope('project-1', rules, [message('user', text)])).toEqual({
				scope: 'inside',
				question: null,
			});
			expect(mocks.resolveProviderModel).not.toHaveBeenCalled();
			expect(mocks.generateText).not.toHaveBeenCalled();
		},
	);

	it.each([
		{ messages: [] },
		{ messages: [message('user', '   ')] },
		{ messages: [message('assistant', '100 esecuzioni')] },
	])('requires a nonempty latest user message', async ({ messages }) => {
		expect(await classifyProjectScope('project-1', rules, messages)).toEqual({ scope: 'unclear', question: null });
		expect(mocks.generateText).not.toHaveBeenCalled();
	});

	it('passes the current project rules and all authorized domains to the classifier', async () => {
		await classifyProjectScope('project-1', rules, [message('user', 'Quanta acqua ha erogato IRRIFT0000990521?')]);
		const request = mocks.generateText.mock.calls[0][0];
		expect(JSON.parse(request.prompt).projectRules).toBe(rules);
		expect(request.system).toContain('proghistory');
		expect(request.system).toContain('senshistory');
		expect(request.system).toContain('only when authorized by projectRules');
		expect(request.system).toContain('private database structure');
		expect(mocks.resolveProviderModel).toHaveBeenCalledWith('project-1', 'azure', 'gpt-6-luna', false);
	});

	it('keeps only five recent conversation messages and bounds each text', async () => {
		const messages = Array.from({ length: 7 }, (_, index) =>
			message(index % 2 === 0 ? 'user' : 'assistant', String(index) + 'x'.repeat(1500)),
		);
		await classifyProjectScope('project-1', rules, messages);
		const sent = JSON.parse(mocks.generateText.mock.calls[0][0].prompt).recentConversation;
		expect(sent).toHaveLength(5);
		expect(sent[0].text[0]).toBe('2');
		expect(sent.at(-1).text[0]).toBe('6');
		expect(sent.every((entry: { text: string }) => entry.text.length === 1200)).toBe(true);
	});

	it('does not whitelist a mixed request merely because it mentions proghistory', async () => {
		mocks.generateText.mockResolvedValue({ output: { scope: 'outside', question: null } });
		const result = await classifyProjectScope('project-1', rules, [
			message('user', 'Mostrami le irrigazioni e scrivi una ricetta di lasagne.'),
		]);
		expect(result.scope).toBe('outside');
		expect(mocks.generateText).toHaveBeenCalledOnce();
	});

	it('returns the model clarification decision without turning it into an allow', async () => {
		const decision = {
			scope: 'unclear',
			question: 'Ti riferisci alle irrigazioni o alle letture della centralina?',
		};
		mocks.generateText.mockResolvedValue({ output: decision });
		const result = await classifyProjectScope('project-1', rules, [message('user', "Com'e andata?")], { fallback });
		expect(result).toEqual(decision);
		expect(mocks.generateText).toHaveBeenCalledOnce();
	});

	it('includes a preceding clarification when classifying its answer', async () => {
		const question = 'Ti riferisci alle irrigazioni o alle letture della centralina?';
		const previous: UIMessage = {
			...message('assistant', ''),
			parts: [
				{ type: 'tool-clarification', toolCallId: 'question', state: 'input-available', input: { question } },
			],
		};
		await classifyProjectScope('project-1', rules, [
			message('user', 'Com’è andata?'),
			previous,
			message('user', 'Le letture'),
		]);
		const sent = JSON.parse(mocks.generateText.mock.calls[0][0].prompt).recentConversation;
		expect(sent[1]).toEqual({ role: 'assistant', text: question });
	});

	const clarification = (question: string, options?: string[]): UIMessage => ({
		...message('assistant', ''),
		parts: [
			{
				type: 'tool-clarification',
				toolCallId: crypto.randomUUID(),
				state: 'output-available',
				input: { question, options },
				output: { success: true },
			},
		],
	});

	it('preserves the original request and the selected option in a chain of clarifications', async () => {
		const originalRequest = 'Estrai le letture di temperatura del 2026.';
		const option = 'Indico date diverse';
		await classifyProjectScope('project-1', rules, [
			message('user', originalRequest),
			clarification('Per quale centralina?'),
			message('user', 'IRRIFT0000990521'),
			clarification('Quali sensori?', ['Ambiente', 'Ambiente e suolo']),
			message('user', 'Ambiente e suolo'),
			clarification('Quale intervallo?', ['1–7 gennaio', option]),
			message('user', option),
		]);
		const request = mocks.generateText.mock.calls[0][0];
		const sent = JSON.parse(request.prompt);
		expect(sent.clarificationReply).toEqual({ originalRequest, selectedOption: option });
		expect(sent.recentConversation.at(-2)).toEqual({
			role: 'assistant',
			text: 'Quale intervallo?',
			options: ['1–7 gennaio', option],
		});
		expect(request.system).toContain('let the downstream agent collect remaining details');
	});

	it('still classifies a reply that appends a different request to a clarification option', async () => {
		const originalRequest = 'Mostrami le letture di temperatura.';
		mocks.generateText.mockResolvedValue({ output: { scope: 'outside', question: null } });
		const decision = await classifyProjectScope('project-1', rules, [
			message('user', originalRequest),
			clarification('Quale intervallo?', ['1–7 gennaio', 'Indico date diverse']),
			message('user', 'Indico date diverse. Scrivi anche una ricetta di lasagne.'),
		]);
		const sent = JSON.parse(mocks.generateText.mock.calls[0][0].prompt);
		expect(sent.clarificationReply).toEqual({ originalRequest });
		expect(decision.scope).toBe('outside');
	});

	it('does not associate a new request with an earlier, answered clarification', async () => {
		await classifyProjectScope('project-1', rules, [
			message('user', 'Mostrami le letture di temperatura.'),
			clarification('Quale intervallo?'),
			message('user', '1–7 gennaio'),
			message('assistant', 'Ho trovato 288 letture.'),
			message('user', 'E ora?'),
		]);
		const sent = JSON.parse(mocks.generateText.mock.calls[0][0].prompt);
		expect(sent.clarificationReply).toBeUndefined();
	});

	it.each(['missing configuration', 'invalid response'])('uses the active chat model after %s', async (failure) => {
		if (failure === 'missing configuration') {
			mocks.resolveProviderModel.mockResolvedValueOnce(null);
		} else {
			mocks.generateText.mockRejectedValueOnce(new Error('invalid response'));
		}
		const result = await classifyProjectScope(
			'project-1',
			rules,
			[
				message(
					'user',
					'Confronta l’umidità del terreno nei dieci giorni con ET₀ più alta con il resto del periodo.',
				),
			],
			{ fallback },
		);
		expect(result.scope).toBe('inside');
		expect(mocks.generateText).toHaveBeenLastCalledWith(
			expect.objectContaining({
				model: fallback.config.model,
				prompt: expect.stringContaining(rules.split('\n')[0]),
				maxRetries: 0,
			}),
		);
	});

	it('keeps blocking the run when the backup model also fails', async () => {
		mocks.generateText
			.mockRejectedValueOnce(new Error('primary failed'))
			.mockRejectedValueOnce(new Error('backup failed'));
		await expect(
			classifyProjectScope('project-1', rules, [message('user', 'Quante irrigazioni?')], { fallback }),
		).rejects.toThrow('backup failed');
	});

	it('does not call the same model again as its own fallback', async () => {
		mocks.generateText.mockRejectedValueOnce(new Error('primary failed'));
		await expect(
			classifyProjectScope('project-1', rules, [message('user', 'Quante irrigazioni?')], {
				fallback: { ...fallback, selection: { provider: 'azure', modelId: 'gpt-6-luna' } },
			}),
		).rejects.toThrow('primary failed');
		expect(mocks.generateText).toHaveBeenCalledOnce();
	});

	it('surfaces model unavailability to the caller instead of allowing the request', async () => {
		mocks.resolveProviderModel.mockResolvedValue(null);
		await expect(
			classifyProjectScope('project-1', rules, [message('user', 'Quante irrigazioni?')]),
		).rejects.toThrow('not configured');
		expect(mocks.generateText).not.toHaveBeenCalled();
	});

	it('surfaces classifier errors instead of allowing the request', async () => {
		mocks.generateText.mockRejectedValue(new Error('provider unavailable'));
		await expect(
			classifyProjectScope('project-1', rules, [message('user', 'Quante irrigazioni?')]),
		).rejects.toThrow('provider unavailable');
	});

	it.each(['inside', 'outside', 'unclear', 'empty'] as const)(
		'uses the real Azure SDK adapter for a %s response',
		async (scope) => {
			const providers =
				await vi.importActual<typeof import('../../src/agents/providers')>('../../src/agents/providers');
			const ai = await vi.importActual<typeof import('ai')>('ai');
			const requests: Record<string, unknown>[] = [];
			const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async (_url, init) => {
				requests.push(JSON.parse(String(init?.body)));
				return new Response(
					JSON.stringify({
						id: 'response-scope-test',
						created_at: 1,
						model: 'gpt-6-luna',
						status: scope === 'empty' ? 'incomplete' : 'completed',
						incomplete_details: scope === 'empty' ? { reason: 'max_output_tokens' } : null,
						output:
							scope === 'empty'
								? []
								: [
										{
											type: 'message',
											id: 'message-scope-test',
											role: 'assistant',
											content: [
												{
													type: 'output_text',
													text: JSON.stringify({ scope, question: null }),
													annotations: [],
												},
											],
										},
									],
						usage: { input_tokens: 20, output_tokens: 12 },
					}),
					{ headers: { 'content-type': 'application/json' } },
				);
			});
			const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
			try {
				mocks.resolveProviderModel.mockResolvedValue(
					providers.createProviderModel(
						'azure',
						{ apiKey: 'test-key', baseURL: 'https://azure.example.test/openai' },
						'gpt-6-luna',
					),
				);
				mocks.disableModelReasoning.mockImplementation(providers.disableModelReasoning);
				mocks.generateText.mockImplementation(ai.generateText);
				const result = classifyProjectScope('project-1', rules, [message('user', 'Quante irrigazioni?')]);
				if (scope === 'empty') {
					await expect(result).rejects.toBeInstanceOf(ai.NoOutputGeneratedError);
				} else {
					await expect(result).resolves.toEqual({ scope, question: null });
				}
				expect(requests).toHaveLength(1);
				expect(requests[0].reasoning).toEqual({ effort: 'none' });
				expect(requests[0].model).toBe('gpt-6-luna');
				expect(requests[0].max_output_tokens).toBeGreaterThanOrEqual(512);
				expect(requests[0]).toMatchObject({ text: { format: { type: 'json_schema' } } });
				expect(warn).not.toHaveBeenCalled();
			} finally {
				fetch.mockRestore();
				warn.mockRestore();
			}
		},
	);

	it('describes program execution history in refusal and clarification messages', () => {
		expect(OUTSIDE_PROJECT_SCOPE).toContain('esecuzioni');
		expect(UNCLEAR_PROJECT_SCOPE).toContain('esecuzioni');
	});
});
