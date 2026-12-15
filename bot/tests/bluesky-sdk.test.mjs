import assert from 'node:assert/strict';
import test from 'node:test';
import { AtpAgent, RichText } from '@atproto/api';

// Exercise the real SDK with local responses while the bot overrides its
// validation library. No requests leave the test process.
test('Bluesky SDK resumes a session, reads a feed and prepares a post', async () => {
    const did = 'did:plc:abcdefghijklmnopqrstuvwx';
    const session = {
        did, handle: 'bus.example.test', accessJwt: 'fixture', refreshJwt: 'fixture',
        active: true, emailConfirmed: true, didDoc: { id: did },
    };
    const uri = 'at://' + did + '/app.bsky.feed.post/3kexample1234';
    const agent = new AtpAgent({
        service: 'https://example.invalid',
        fetch: async input => {
            const method = new URL(input.url ?? input).pathname.split('/').pop();
            switch (method) {
                case 'com.atproto.server.createSession':
                case 'com.atproto.server.refreshSession':
                case 'com.atproto.server.getSession':
                    return Response.json(session);
                case 'app.bsky.feed.getAuthorFeed':
                    return Response.json({ feed: [] });
                case 'com.atproto.repo.createRecord':
                    return Response.json({ uri, cid: 'bafyreiaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' });
                case 'app.bsky.actor.getProfile':
                    return Response.json({ error: 'InvalidRequest', message: 'Unknown actor' }, { status: 400 });
                default:
                    assert.fail(method);
            }
        },
    });
    await agent.login({ identifier: session.handle, password: crypto.randomUUID() });
    await agent.resumeSession({ ...session });
    assert.equal(agent.session.did, did);
    assert.deepEqual((await agent.getAuthorFeed({ actor: did })).data.feed, []);
    const text = new RichText({ text: 'Bristol buses https://example.test' });
    await text.detectFacets(agent);
    assert.equal(text.facets.length, 1);
    assert.equal((await agent.post({ text: text.text, facets: text.facets })).uri, uri);
    await assert.rejects(agent.getProfile({ actor: did }), { status: 400, error: 'InvalidRequest' });
});
