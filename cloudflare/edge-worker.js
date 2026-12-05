// Edge failover Worker: one public name in front of the two VMs.
//
//   /config        answered here: tells the page its two feeds are <this host>/a and <this host>/b
//   /a/...         VM A only (ORIGIN_A); the page keeps one live price feed to each VM, as today
//   /b/...         VM B only (ORIGIN_B)
//   anything else  VM A or B: the preferred VM first; no answer within HEDGE_MS (or an error)
//                  -> the same request also goes to the other VM. Orders carry an order_id, so the
//                  journals keep one copy even when both VMs receive it.
//
// Settings (Worker -> Settings -> Variables and Secrets):
//   ORIGIN_A, ORIGIN_B                        the per-VM hostnames, e.g. market-a.example.com
//   ACCESS_CLIENT_ID, ACCESS_CLIENT_SECRET    (secrets, optional) Cloudflare Access service token,
//                                             once the per-VM names are locked to this Worker

const HEDGE_MS = 300;        // no answer by then: also try the other VM
const TIMEOUT_MS = 6000;     // give up on one VM after this
const WS_CONNECT_MS = 1500;  // a WebSocket not accepted by then: try the other VM
const DOWN_FOR_MS = 10000;   // after a failure, prefer the other VM for this long, then try again

// Which VM failed recently. Kept per Worker instance (each Cloudflare location has its own), which is
// enough: it only decides which VM is asked first.
const downUntil = { a: 0, b: 0 };
const markDown = vm => { downUntil[vm] = Date.now() + DOWN_FOR_MS; };
const markUp = vm => { downUntil[vm] = 0; };
function preferred() {
  const now = Date.now();
  return downUntil.a > now && downUntil.b <= now ? ['b', 'a'] : ['a', 'b'];
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const origins = { a: env.ORIGIN_A, b: env.ORIGIN_B };
    if (!origins.a || !origins.b) return new Response('ORIGIN_A / ORIGIN_B not set', { status: 500 });

    if (url.pathname === '/config') {
      return Response.json({ feeds: [`${url.host}/a`, `${url.host}/b`] }, { headers: { 'Cache-Control': 'no-store' } });
    }

    const pinned = url.pathname.match(/^\/(a|b)(\/.*)$/);
    if (pinned) {
      const vm = pinned[1];
      try {
        const res = await forward(request, env, origins[vm], pinned[2] + url.search, TIMEOUT_MS);
        if (res.status < 500) markUp(vm); else markDown(vm);
        return res;
      } catch {
        markDown(vm);
        return new Response('VM unavailable', { status: 502 });
      }
    }

    const order = preferred();
    const path = url.pathname + url.search;
    if (request.headers.get('Upgrade')?.toLowerCase() === 'websocket') return websocket(request, env, origins, order, path);
    return hedged(request, env, origins, order, path);
  },
};

// One request to one VM. The browser's headers are passed on; the Access token is added if set.
async function forward(request, env, host, path, ms, body) {
  const headers = new Headers(request.headers);
  headers.delete('host');
  const client = request.headers.get('CF-Connecting-IP');
  if (client) headers.set('X-Client-IP', client);
  if (env.ACCESS_CLIENT_ID && env.ACCESS_CLIENT_SECRET) {
    headers.set('CF-Access-Client-Id', env.ACCESS_CLIENT_ID);
    headers.set('CF-Access-Client-Secret', env.ACCESS_CLIENT_SECRET);
  }
  const noBody = request.method === 'GET' || request.method === 'HEAD';
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), ms);
  try {
    return await fetch(`https://${host}${path}`, {
      method: request.method, headers, redirect: 'manual', signal: ctl.signal,
      body: noBody ? undefined : (body ?? request.body),
    });
  } finally {
    clearTimeout(timer);
  }
}

// HTTP: preferred VM first; after HEDGE_MS without an answer, or on an error / 5xx, the other VM too.
// The first good answer (anything below 500, e.g. 200 or a 4xx like 429) goes back to the browser.
async function hedged(request, env, origins, order, path) {
  const noBody = request.method === 'GET' || request.method === 'HEAD';
  const body = noBody ? undefined : await request.arrayBuffer();   // read once, so it can be sent twice
  return new Promise(resolve => {
    let done = false, pending = 0, next = 0, last = null;
    const finish = res => { if (!done) { done = true; resolve(res); } };
    const settleIfAllFailed = () => {
      if (!pending && next >= order.length) finish(last ?? new Response('No VM answered', { status: 502 }));
    };
    const start = () => {
      if (done || next >= order.length) return;
      const vm = order[next++];
      pending++;
      forward(request, env, origins[vm], path, TIMEOUT_MS, body).then(res => {
        pending--;
        if (res.status < 500) {
          markUp(vm);
          if (vm !== order[0] && !done) markDown(order[0]);   // the other VM answered first: prefer it for now
          return finish(res);
        }
        markDown(vm); last = res; start(); settleIfAllFailed();
      }).catch(() => {
        pending--; markDown(vm); start(); settleIfAllFailed();
      });
    };
    start();
    setTimeout(start, HEDGE_MS);
  });
}

// WebSocket on the shared path (/ws/market without /a or /b): connect to the preferred VM, else the other.
async function websocket(request, env, origins, order, path) {
  for (const vm of order) {
    try {
      const res = await forward(request, env, origins[vm], path, WS_CONNECT_MS);
      if (res.status === 101) { markUp(vm); return res; }
      markDown(vm);
    } catch {
      markDown(vm);
    }
  }
  return new Response('No VM available', { status: 502 });
}
