'use strict';
'require view';
'require rpc';
'require poll';
'require dom';

var readFlow = rpc.declare({ object: 'openmptcprouter', method: 'traffic_flow', expect: { '': {} } });
var protocols = ['ICMP', 'TCP', 'UDP'];

function routeFor(protocol, state) {
	var proxy = /^(shadowsocks(?:-rust|-go)?|xray(?:-.+)?|v2ray(?:-.+)?)$/.test(state.proxy || '');
	var tcpProxy = protocol === 'TCP' && proxy;
	if (tcpProxy || state.vpn === 'glorytun_tcp') {
		var transport = tcpProxy ? _('Proxy') : _('Glorytun TCP');
		return { mode: !state.mptcp_enabled ? 'single' : state.mptcp_scheduler === 'bpf_red' ? 'duplicate' : 'mptcp',
			label: state.mptcp_enabled ? transport + ' / MPTCP' : transport + ' / TCP',
			viaVps: true, available: tcpProxy || state.tunnel_up };
	}
	if (state.vpn === 'none') return { mode: 'direct', label: _('Direct Internet'), viaVps: false, available: true };
	if (state.vpn === 'mqvpn') return { mode: state.mqvpn_scheduler === 'minrtt' ? 'minrtt' : state.mqvpn_scheduler === 'wlb' ? 'balanced' : 'mqvpn',
		label: 'MQVPN', viaVps: true, available: state.tunnel_up };
	if (state.vpn) return { mode: 'unknown', label: state.vpn, viaVps: true, available: state.tunnel_up };
	return { mode: 'unknown', label: _('Undetermined'), viaVps: null, available: false };
}

function pathsFor(route, links) {
	if (!route.available || route.mode === 'unknown') return [];
	var active = links.filter(function(link) { return link.up && link.role !== 'backup' && link.role !== 'handover'; });
	if (!active.length) active = links.filter(function(link) { return link.up; });
	if (route.mode === 'direct' || route.mode === 'single') return active.slice(0, 1);
	if (route.mode === 'minrtt' && active.length > 1) {
		if (active.some(function(link) { return !Number.isFinite(link.rtt); })) return [];
		return active.slice().sort(function(a, b) { return a.rtt - b.rtt; }).slice(0, 1);
	}
	return active;
}

function rateLabel(bytesPerSecond) {
	if (bytesPerSecond == null) return '—';
	var bits = bytesPerSecond * 8;
	if (bits < 1000) return '%d bit/s'.format(Math.round(bits));
	if (bits < 1000000) return '%.1f kbit/s'.format(bits / 1000);
	return '%.1f Mbit/s'.format(bits / 1000000);
}

function difference(current, old, duration) {
	return Number.isFinite(current) && Number.isFinite(old) && current >= old && duration > 0 ? (current - old) / duration : null;
}

function packetLane(link, index, mode, active, pulse) {
	var letters = 'ABCD';
	var packets = pulse ? [0, 1, 2, 3].map(function(slot) {
		var letter = mode === 'duplicate' ? letters[slot] : letters[(slot + index) % letters.length];
		return E('span', { 'class': 'omr-flow-packet', 'style': 'animation-delay:' + (slot * -1.3) + 's' }, letter);
	}) : [];
	return E('div', { 'class': 'omr-flow-lane' + (active ? ' is-active' : ''), 'data-color': index % 4 }, [
		E('span', {}, [link.name, !link.up ? ' · ' + _('Down') : link.role === 'backup' ? ' · ' + _('Backup') : '']),
		E('div', { 'class': 'omr-flow-track', 'aria-hidden': 'true' }, packets)
	]);
}

function diagram(protocol, state, links) {
	var route = routeFor(protocol, state);
	var eligible = pathsFor(route, links);
	var active = new Set(eligible.map(function(link) { return link.name; }));
	var message = {
		duplicate: _('The same data is sent on the eligible paths.'),
		mptcp: _('MPTCP schedules data across eligible subflows.'),
		balanced: _('WLB distributes datagrams across eligible paths.'),
		minrtt: _('MQVPN prefers the eligible path with the lowest RTT.'),
		mqvpn: _('MQVPN selects paths using the configured scheduler.'),
		direct: _('The preferred WAN sends this traffic directly.'),
		single: _('This route uses a single WAN.'),
		unknown: _('Per-path behavior is unavailable for this transport.')
	}[route.mode];
	if (route.viaVps && !route.available) message = _('Tunnel unavailable.');
	else if (route.mode === 'minrtt' && route.available && !eligible.length && links.some(function(link) { return link.up; }))
		message = _('Waiting for WAN latency measurements.');
	return E('section', { 'class': 'omr-flow-chart', 'data-protocol': protocol }, [
		E('h3', {}, protocol + ' · ' + route.label),
		E('div', { 'class': 'omr-flow-diagram' }, [
			E('span', { 'class': 'omr-flow-endpoint omr-flow-router' }, _('Router')),
			E('div', { 'class': 'omr-flow-lanes' }, links.map(function(link, index) {
				return packetLane(link, index, route.mode, active.has(link.name),
					active.has(link.name) && (link.rxRate > 0 || link.txRate > 0));
			})),
			E('span', { 'class': 'omr-flow-endpoint omr-flow-cloud' }, route.viaVps == null ? '—' : route.viaVps ? _('VPS') : _('Internet'))
		]),
		E('p', {}, message)
	]);
}

return view.extend({
	render: function() {
		var previous = {}, sampledAt = 0, signature = '', mounted = false;
		var summary = E('p'), metrics = E('div', { 'class': 'omr-flow-metrics' });
		var diagrams = E('div', { 'class': 'omr-flow-diagrams' });
		var button = E('button', { 'class': 'cbi-button', 'type': 'button', 'aria-pressed': 'false' }, _('Pause animation'));
		var status = E('p', { 'role': 'status' }, _('Reading router status…'));
		var root = E('div', { 'class': 'omr-flow' }, [
			E('link', { 'rel': 'stylesheet', 'href': L.resource('openmptcprouter/traffic-flow.css') }),
			E('h2', {}, _('Traffic flow')), summary, status,
			E('p', {}, _('WAN rates are measured totals. The animation illustrates the current routing policy.')),
			metrics, button, diagrams
		]);
		button.addEventListener('click', function() {
			var paused = root.classList.toggle('is-paused');
			button.textContent = paused ? _('Resume animation') : _('Pause animation');
			button.setAttribute('aria-pressed', String(paused));
		});
		function update() {
			if (mounted && !root.isConnected) { poll.remove(update); return; }
			mounted = root.isConnected;
			return L.resolveDefault(readFlow(), null).then(function(state) {
				if (!state || state.wans == null) {
					status.textContent = _('Router status unavailable');
					summary.textContent = '';
					dom.content(metrics, []); dom.content(diagrams, []);
					previous = {}; sampledAt = 0; signature = '';
					return;
				}
				var now = Date.now(), duration = sampledAt ? (now - sampledAt) / 1000 : 0, next = {};
				var links = (Array.isArray(state.wans) ? state.wans : []).map(function(link) {
					var old = previous[link.name] || {};
					next[link.name] = link;
					link.rxRate = link.up && old.up && link.device === old.device ? difference(link.rx, old.rx, duration) : null;
					link.txRate = link.up && old.up && link.device === old.device ? difference(link.tx, old.tx, duration) : null;
					return link;
				});
				previous = next; sampledAt = now;
				status.textContent = links.length ? '' : _('No multipath WAN configured.');
				summary.textContent = [ _('Tunnel') + ' ' + (state.vpn || '—'), _('Proxy') + ' ' + (state.proxy || '—'),
					'MPTCP ' + (state.mptcp_enabled ? state.mptcp_scheduler || '—' : _('disabled')),
					'TCP CC ' + (state.tcp_cc || '—'),
					state.vpn === 'mqvpn' ? 'MQVPN ' + (state.mqvpn_scheduler || '—') + (state.mqvpn_cc ? ' / ' + state.mqvpn_cc : '') : null
				].filter(Boolean).join(' · ');
				dom.content(metrics, links.map(function(link) {
					return E('div', {}, [ E('strong', {}, link.name), ' ↓ ' + rateLabel(link.rxRate) + ' ↑ ' + rateLabel(link.txRate) ]);
				}));
				var nextSignature = JSON.stringify([state.vpn, state.tunnel_up, state.proxy, state.mptcp_enabled, state.mptcp_scheduler,
					state.mqvpn_scheduler, links.map(function(link) {
						return [link.name, link.up, link.role, link.rxRate > 0 || link.txRate > 0];
					}), pathsFor({ available: true, mode: 'minrtt' }, links).map(function(link) { return link.name; })]);
				if (nextSignature !== signature) {
					signature = nextSignature;
					dom.content(diagrams, links.length ? protocols.map(function(protocol) { return diagram(protocol, state, links); }) : []);
				}
			});
		}
		poll.add(update, 5);
		return root;
	},
	handleSave: null,
	handleSaveApply: null,
	handleReset: null
});
