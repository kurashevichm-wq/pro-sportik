(() => {
  'use strict';

  const V2_LAUNCH_DATE = '2026-12-23';
  const V2_LAUNCH_LABEL = 'v2.0 · 23.12';

  const state = {
    raw: null,
    startingBank: 1000,
    flatStake: 20,
    picks: [],
    chartRange: 'all', // '7' | '30' | 'all'
    chartAxis: 'eur',  // 'eur' | 'units'
    activeTab: 'sport', // 'sport' | 'market' | 'league' | 'month'
    filterSearch: '',
    filterSport: 'all',
    filterMarket: 'all',
    filterStatus: 'all',
    expandedIds: new Set(),
    chartPoints: [],
    hoveredIdx: -1
  };

  /* ---------- Utilities ---------- */
  function escapeHtml(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function toNumber(val, fallback = null) {
    if (val === null || val === undefined || val === '') return fallback;
    const n = Number(val);
    return Number.isFinite(n) ? n : fallback;
  }

  function fmtSigned(num, decimals = 2, suffix = '') {
    if (!Number.isFinite(num)) return '—';
    const sign = num > 0 ? '+' : '';
    return `${sign}${num.toFixed(decimals)}${suffix}`;
  }

  function fmtDateShort(isoDate) {
    if (!isoDate || typeof isoDate !== 'string') return '—';
    const parts = isoDate.split('-');
    if (parts.length !== 3) return isoDate;
    return `${parts[2]}.${parts[1]}`;
  }

  function fmtDateFull(isoDate) {
    if (!isoDate || typeof isoDate !== 'string') return '—';
    const parts = isoDate.split('-');
    if (parts.length !== 3) return isoDate;
    return `${parts[2]}.${parts[1]}.${parts[0]}`;
  }

  function fmtMonthLabel(isoDate) {
    if (!isoDate || typeof isoDate !== 'string') return 'Неизвестно';
    const parts = isoDate.split('-');
    if (parts.length < 2) return isoDate;
    const months = [
      'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
      'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь'
    ];
    const mIdx = parseInt(parts[1], 10) - 1;
    const mName = months[mIdx] || parts[1];
    return `${mName} ${parts[0]}`;
  }

  function pad2(n) {
    return String(n).padStart(2, '0');
  }

  /* ---------- Backward-Compatible Normalizer (v1.0 + v2.0) ---------- */
  function normalizeMarketType(rawType, marketText) {
    const t = String(rawType || '').trim().toLowerCase();
    const m = String(marketText || '').trim().toLowerCase();

    if (t.includes('двойн') || t === 'double_chance' || /\b(1x|x2|12|1х|х2)\b/i.test(m)) {
      return 'Двойной шанс';
    }
    if (t.includes('обе заб') || t === 'btts' || t === 'оз' || m.includes('обе заб') || m.includes('оз')) {
      return 'Обе забьют';
    }
    if (t.includes('инд') || t === 'team_totals' || t === 'итб' || t === 'итм' || /\bит[бм]\b/i.test(m)) {
      return 'Инд. тотал';
    }
    if (t.includes('фор') || t === 'spreads' || /\bфора\b/i.test(m) || /\bф[12]\b/i.test(m)) {
      return 'Фора';
    }
    if (t.includes('исход') || t === 'h2h' || /\bп[12]\b/i.test(m) || m.includes('победа') || m.includes('ничья')) {
      return 'Исход';
    }
    if (t.includes('тотал') || t === 'totals' || t === 'тб' || t === 'тм' || /\bт[бм]\b/i.test(m) || m.includes('тотал')) {
      return 'Тотал';
    }
    return 'Тотал';
  }

  function normalizeTimeScope(rawScope, sport) {
    const s = String(rawScope || '').trim().toLowerCase();
    if (s === 'regular_time' || s.includes('осн') || s.includes('90') || s.includes('60')) {
      return 'Осн. время';
    }
    if (s === 'incl_ot' || s.includes('от') || s.includes('овертайм') || s.includes('буллит')) {
      return 'С учётом ОТ';
    }
    return sport === 'Хоккей' ? 'С учётом ОТ' : 'Осн. время';
  }

  function normalizeStatus(rawStatus) {
    const s = String(rawStatus || 'PENDING').trim().toUpperCase();
    if (['WIN', 'LOSS', 'VOID', 'HALF_WIN', 'HALF_LOSS', 'PENDING'].includes(s)) {
      return s;
    }
    if (s === 'PUSH' || s === 'REFUND' || s === 'CANCELLED') return 'VOID';
    return 'PENDING';
  }

  function computeProfitUnits(status, openOdds, rawUnits) {
    const given = toNumber(rawUnits, null);
    if (given !== null) return given;
    const o = toNumber(openOdds, 0);
    if (status === 'WIN') return o > 1 ? +(o - 1).toFixed(4) : 0;
    if (status === 'HALF_WIN') return o > 1 ? +((o - 1) * 0.5).toFixed(4) : 0;
    if (status === 'LOSS') return -1;
    if (status === 'HALF_LOSS') return -0.5;
    return 0; // VOID or PENDING
  }

  function formatScore(regScore, finalScore, fallbackScore) {
    const reg = regScore ? String(regScore).trim() : '';
    const fin = finalScore ? String(finalScore).trim() : '';
    const fb = fallbackScore ? String(fallbackScore).trim() : '';

    if (reg && fin) {
      if (reg !== fin) return `${reg} (${fin} ОТ)`;
      return reg;
    }
    if (fin) return fin;
    if (reg) return reg;
    if (fb) return fb;
    return '—';
  }

  function formatBookmaker(bk) {
    if (!bk) return '';
    const map = {
      pinnacle: 'Pinnacle',
      betfair_ex_eu: 'Betfair',
      onexbet: '1xBet',
      marathonbet: 'Marathon',
      unibet_eu: 'Unibet',
      williamhill: 'William Hill',
      betsson: 'Betsson',
      nordicbet: 'NordicBet',
      coolbet: 'Coolbet',
      tipico_de: 'Tipico',
      matchbook: 'Matchbook',
      betclic_fr: 'Betclic'
    };
    const key = String(bk).trim().toLowerCase();
    return map[key] || String(bk).trim();
  }

  function normalizePick(p, index, flatStake) {
    const sport = p.sport || 'Спорт';
    const league = p.league || '—';
    const openOdds = toNumber(p.open_odds ?? p.odds_open ?? p.odds, 0);
    const closeOdds = toNumber(p.close_odds ?? p.odds_close, null);
    const sharpOdds = toNumber(p.sharp_odds ?? p.pinnacle_odds, null);
    const stake = toNumber(p.stake, flatStake);
    const status = normalizeStatus(p.status);
    const profitUnits = computeProfitUnits(status, openOdds, p.profit_units);
    const profitEur = +(profitUnits * stake).toFixed(2);
    const clvPct = toNumber(p.clv_pct, null);
    const marketText = p.market || '—';
    const marketType = normalizeMarketType(p.market_type, marketText);
    const timeScope = normalizeTimeScope(p.time_scope, sport);
    const scoreText = formatScore(p.reg_score, p.final_score, p.score);

    return {
      id: p.id || `pick-${index}`,
      date: p.date || '',
      commenceUtc: p.commence_utc || '',
      kickoff: p.kickoff || '',
      sport,
      league,
      match: p.match || '—',
      market: marketText,
      marketType,
      timeScope,
      openOdds,
      closeOdds,
      sharpOdds,
      bookmaker: formatBookmaker(p.bookmaker),
      clvPct,
      stake,
      status,
      profitUnits,
      profitEur,
      scoreText,
      reasoning: p.reasoning ? String(p.reasoning).trim() : '',
      keyFactors: Array.isArray(p.key_factors) ? p.key_factors.filter(Boolean) : []
    };
  }

  function isSettled(status) {
    return status !== 'PENDING';
  }

  /* ---------- Data Loading (JSON with data.js fallback) ---------- */
  async function loadData() {
    try {
      const resp = await fetch(`data.json?t=${Date.now()}`, { cache: 'no-store' });
      if (resp.ok) {
        return await resp.json();
      }
    } catch (_) {
      // Expected when opened locally via file://
    }
    if (window.PRO_SPORTIK_DATA && typeof window.PRO_SPORTIK_DATA === 'object') {
      return window.PRO_SPORTIK_DATA;
    }
    return {
      starting_bank: 1000,
      flat_stake: 20,
      channel_url: 'https://t.me/pro_sportik_ai',
      updated_at: '—',
      picks: []
    };
  }

  /* ---------- KPI & Stats Computation ---------- */
  function computeSummary(picks, startingBank) {
    let bank = startingBank;
    let peakBank = startingBank;
    let maxDrawdownPct = 0;

    let settledCount = 0;
    let turnover = 0;
    let netEur = 0;
    let netUnits = 0;

    let wins = 0;
    let losses = 0;
    let voids = 0;
    let halfWins = 0;
    let halfLosses = 0;
    let pending = 0;

    let oddsSum = 0;
    let oddsCount = 0;
    let clvSum = 0;
    let clvCount = 0;
    let clvPosCount = 0;

    const chronological = [...picks].sort((a, b) => {
      const da = a.date || '';
      const db = b.date || '';
      if (da !== db) return da.localeCompare(db);
      return a.id.localeCompare(b.id);
    });

    chronological.forEach((p) => {
      if (p.openOdds > 0) {
        oddsSum += p.openOdds;
        oddsCount += 1;
      }
      if (p.clvPct !== null) {
        clvSum += p.clvPct;
        clvCount += 1;
        if (p.clvPct > 0) clvPosCount += 1;
      }

      if (!isSettled(p.status)) {
        pending += 1;
        return;
      }

      settledCount += 1;
      if (p.status === 'WIN') wins += 1;
      else if (p.status === 'HALF_WIN') halfWins += 1;
      else if (p.status === 'LOSS') losses += 1;
      else if (p.status === 'HALF_LOSS') halfLosses += 1;
      else if (p.status === 'VOID') voids += 1;

      if (p.status !== 'VOID') {
        turnover += p.stake;
      }

      netEur += p.profitEur;
      netUnits += p.profitUnits;
      bank = +(bank + p.profitEur).toFixed(2);

      if (bank > peakBank) {
        peakBank = bank;
      }
      if (peakBank > 0) {
        const dd = ((peakBank - bank) / peakBank) * 100;
        if (dd > maxDrawdownPct) maxDrawdownPct = dd;
      }
    });

    const roiPct = turnover > 0 ? (netEur / turnover) * 100 : 0;
    const effectiveWins = wins + halfWins * 0.5;
    const effectiveLosses = losses + halfLosses * 0.5;
    const gradedDecisions = effectiveWins + effectiveLosses;
    const winRatePct = gradedDecisions > 0 ? (effectiveWins / gradedDecisions) * 100 : 0;
    const avgOdds = oddsCount > 0 ? oddsSum / oddsCount : 0;
    const avgClv = clvCount > 0 ? clvSum / clvCount : null;
    const bankDeltaPct = startingBank > 0 ? ((bank - startingBank) / startingBank) * 100 : 0;

    return {
      bank,
      bankDeltaEur: +(bank - startingBank).toFixed(2),
      bankDeltaPct,
      turnover,
      roiPct,
      netEur: +netEur.toFixed(2),
      netUnits: +netUnits.toFixed(2),
      settledCount,
      totalCount: picks.length,
      pending,
      wins,
      losses,
      voids,
      halfWins,
      halfLosses,
      winRatePct,
      avgOdds,
      avgClv,
      clvCount,
      clvPosCount,
      maxDrawdownPct
    };
  }

  function renderHeaderAndKpis(summary) {
    const channelUrl = state.raw.channel_url || 'https://t.me/pro_sportik_ai';
    document.getElementById('topChannelLink').href = channelUrl;
    document.getElementById('footChannelLink').href = channelUrl;

    document.getElementById('heroCounter').innerHTML =
      `<span class="accent">${pad2(summary.settledCount)}</span> / ${pad2(summary.totalCount)} ставок`;

    document.getElementById('heroUpdated').textContent =
      `Обновлено: ${state.raw.updated_at || '—'}`;

    // 1. Current Bank
    const bankEl = document.getElementById('kpiBank');
    bankEl.textContent = `${summary.bank.toFixed(2)} €`;

    const bankDeltaEl = document.getElementById('kpiBankDelta');
    const deltaSignClass = summary.bankDeltaEur > 0 ? 'val-pos' : summary.bankDeltaEur < 0 ? 'val-neg' : 'val-muted';
    bankDeltaEl.innerHTML =
      `<span class="${deltaSignClass}">${fmtSigned(summary.bankDeltaEur, 2, ' €')} (${fmtSigned(summary.bankDeltaPct, 1, '%')})</span>`;

    // 2. ROI
    const roiEl = document.getElementById('kpiRoi');
    roiEl.textContent = summary.turnover > 0 ? fmtSigned(summary.roiPct, 1, '%') : '0.0%';
    roiEl.className = `kpi-value ${summary.roiPct > 0 ? 'val-pos' : summary.roiPct < 0 ? 'val-neg' : ''}`;
    document.getElementById('kpiTurnover').textContent = `Оборот: ${summary.turnover.toFixed(0)} €`;

    // 3. Net Profit
    const profUEl = document.getElementById('kpiProfitU');
    profUEl.textContent = fmtSigned(summary.netUnits, 2, ' u');
    profUEl.className = `kpi-value ${summary.netUnits > 0 ? 'val-pos' : summary.netUnits < 0 ? 'val-neg' : ''}`;
    document.getElementById('kpiProfitEur').textContent = `${fmtSigned(summary.netEur, 2, ' €')} · 1u = ${state.flatStake} €`;

    // 4. Win Rate
    document.getElementById('kpiWinRate').textContent =
      summary.settledCount > 0 ? `${summary.winRatePct.toFixed(1)}%` : '—';
    const wDisplay = summary.halfWins > 0 ? `${summary.wins}+${summary.halfWins}½` : `${summary.wins}`;
    const lDisplay = summary.halfLosses > 0 ? `${summary.losses}+${summary.halfLosses}½` : `${summary.losses}`;
    document.getElementById('kpiRecord').textContent = `${wDisplay}W / ${lDisplay}L / ${summary.voids}V`;

    // 5. Avg CLV
    const clvEl = document.getElementById('kpiClv');
    if (summary.avgClv !== null) {
      clvEl.textContent = fmtSigned(summary.avgClv, 2, '%');
      clvEl.className = `kpi-value ${summary.avgClv > 0 ? 'val-pos' : summary.avgClv < 0 ? 'val-neg' : ''}`;
      document.getElementById('kpiClvSub').textContent =
        `В плюсе: ${summary.clvPosCount} из ${summary.clvCount}`;
    } else {
      clvEl.textContent = '—';
      clvEl.className = 'kpi-value val-muted';
      document.getElementById('kpiClvSub').textContent = 'Ожидание замеров';
    }

    // 6. Avg Odds & Max Drawdown
    document.getElementById('kpiAvgOdds').textContent =
      summary.avgOdds > 0 ? summary.avgOdds.toFixed(2) : '—';
    const ddEl = document.getElementById('kpiMaxDd');
    ddEl.innerHTML = summary.maxDrawdownPct > 0
      ? `Max DD: <span class="val-neg">-${summary.maxDrawdownPct.toFixed(1)}%</span>`
      : 'Max DD: 0.0%';
  }

  /* ---------- Equity Curve (HTML5 Canvas) ---------- */
  function buildEquitySeries() {
    const settled = state.picks
      .filter((p) => isSettled(p.status))
      .sort((a, b) => {
        if (a.date !== b.date) return a.date.localeCompare(b.date);
        return a.id.localeCompare(b.id);
      });

    let runningBank = state.startingBank;
    let runningUnits = 0;

    const fullPoints = [
      {
        isStart: true,
        date: settled.length ? settled[0].date : V2_LAUNCH_DATE,
        label: 'Старт',
        match: 'Начальный банк',
        market: 'Точка отсчёта',
        openOdds: null,
        status: 'START',
        profitEur: 0,
        profitUnits: 0,
        bank: runningBank,
        units: 0
      }
    ];

    settled.forEach((p) => {
      runningBank = +(runningBank + p.profitEur).toFixed(2);
      runningUnits = +(runningUnits + p.profitUnits).toFixed(2);
      fullPoints.push({
        isStart: false,
        date: p.date,
        label: fmtDateShort(p.date),
        match: p.match,
        market: p.market,
        openOdds: p.openOdds,
        status: p.status,
        profitEur: p.profitEur,
        profitUnits: p.profitUnits,
        bank: runningBank,
        units: runningUnits
      });
    });

    if (state.chartRange === 'all' || fullPoints.length <= 2) {
      return fullPoints;
    }

    const days = parseInt(state.chartRange, 10);
    const latestDateStr = fullPoints[fullPoints.length - 1].date;
    const latestMs = Date.parse(latestDateStr);
    if (!Number.isFinite(latestMs)) return fullPoints;

    const cutoffMs = latestMs - days * 86400 * 1000;
    const filtered = [];
    let anchor = fullPoints[0];

    for (let i = 1; i < fullPoints.length; i++) {
      const ptMs = Date.parse(fullPoints[i].date);
      if (Number.isFinite(ptMs) && ptMs < cutoffMs) {
        anchor = fullPoints[i];
      } else {
        filtered.push(fullPoints[i]);
      }
    }

    return [
      {
        ...anchor,
        isStart: true,
        label: fmtDateShort(anchor.date)
      },
      ...filtered
    ];
  }

  function renderChart() {
    const canvas = document.getElementById('equityCanvas');
    const stage = document.getElementById('chartStage');
    if (!canvas || !stage) return;

    const rect = stage.getBoundingClientRect();
    const width = Math.max(260, Math.floor(rect.width));
    const height = Math.max(180, Math.floor(rect.height));
    const dpr = Math.min(window.devicePixelRatio || 1, 2);

    canvas.width = width * dpr;
    canvas.height = height * dpr;

    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    const series = buildEquitySeries();
    const isEur = state.chartAxis === 'eur';
    const baseVal = isEur ? state.startingBank : 0;

    document.getElementById('legendCurveLabel').textContent = isEur ? 'Баланс (€)' : 'Профит (u)';
    document.getElementById('legendBaseLabel').textContent = isEur
      ? `Старт ${state.startingBank.toFixed(0)} €`
      : 'Ноль (0.00 u)';
    document.getElementById('chartPointCount').textContent =
      `Сделок на графике: ${Math.max(0, series.length - 1)}`;

    const pad = { top: 22, right: 20, bottom: 32, left: width < 480 ? 48 : 60 };
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;

    const values = series.map((pt) => (isEur ? pt.bank : pt.units));
    values.push(baseVal);
    let minV = Math.min(...values);
    let maxV = Math.max(...values);

    const span = maxV - minV;
    const margin = span > 0 ? span * 0.16 : (isEur ? 40 : 2);
    minV -= margin;
    maxV += margin;

    const xFor = (idx) => {
      if (series.length <= 1) return pad.left + plotW / 2;
      return pad.left + (idx / (series.length - 1)) * plotW;
    };

    const yFor = (val) => {
      const ratio = (val - minV) / (maxV - minV || 1);
      return pad.top + plotH * (1 - ratio);
    };

    // Subtle horizontal grid lines
    const gridCount = 4;
    ctx.font = '11px "JetBrains Mono", monospace';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';

    for (let i = 0; i <= gridCount; i++) {
      const val = minV + ((maxV - minV) * i) / gridCount;
      const y = yFor(val);

      ctx.strokeStyle = 'rgba(255, 255, 255, 0.05)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(width - pad.right, y);
      ctx.stroke();

      ctx.fillStyle = '#5C5C66';
      const label = isEur ? `${Math.round(val)}€` : `${val >= 0 ? '+' : ''}${val.toFixed(1)}u`;
      ctx.fillText(label, pad.left - 8, y);
    }

    // Dashed baseline (1000 EUR or 0 u)
    const baseY = yFor(baseVal);
    ctx.save();
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.28)';
    ctx.lineWidth = 1;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(pad.left, baseY);
    ctx.lineTo(width - pad.right, baseY);
    ctx.stroke();
    ctx.restore();

    // Subtle vertical v2.0 milestone marker
    let v2X = null;
    if (series.length >= 2) {
      let firstV2Idx = series.findIndex((pt, idx) => idx > 0 && pt.date >= V2_LAUNCH_DATE);
      if (firstV2Idx > 0) {
        v2X = (xFor(firstV2Idx - 1) + xFor(firstV2Idx)) / 2;
      } else if (series[series.length - 1].date < V2_LAUNCH_DATE) {
        // v2.0 starts right at the right edge after the last v1.0 bet
        v2X = width - pad.right - 2;
      }
    }

    if (v2X !== null) {
      ctx.save();
      ctx.strokeStyle = '#FF8A3D73';
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 4]);
      ctx.beginPath();
      ctx.moveTo(v2X, pad.top);
      ctx.lineTo(v2X, pad.top + plotH);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.fillStyle = '#FF8A3D';
      ctx.font = '600 10px "JetBrains Mono", monospace';
      ctx.textAlign = v2X > width - 110 ? 'right' : 'left';
      ctx.textBaseline = 'top';
      const tx = v2X > width - 110 ? v2X - 6 : v2X + 6;
      ctx.fillText(V2_LAUNCH_LABEL, tx, pad.top + 2);
      ctx.restore();
    }

    // Compute pixel coordinates
    const coords = series.map((pt, idx) => ({
      ...pt,
      x: xFor(idx),
      y: yFor(isEur ? pt.bank : pt.units)
    }));
    state.chartPoints = coords;

    // Area gradient fill under curve (#FF8A3D22)
    if (coords.length >= 2) {
      const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
      grad.addColorStop(0, 'rgba(255, 138, 61, 0.16)');
      grad.addColorStop(1, 'rgba(255, 138, 61, 0.0)');

      ctx.beginPath();
      ctx.moveTo(coords[0].x, pad.top + plotH);
      coords.forEach((pt) => ctx.lineTo(pt.x, pt.y));
      ctx.lineTo(coords[coords.length - 1].x, pad.top + plotH);
      ctx.closePath();
      ctx.fillStyle = grad;
      ctx.fill();

      // Main amber curve
      ctx.beginPath();
      coords.forEach((pt, idx) => {
        if (idx === 0) ctx.moveTo(pt.x, pt.y);
        else ctx.lineTo(pt.x, pt.y);
      });
      ctx.strokeStyle = '#FF8A3D';
      ctx.lineWidth = 2.2;
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      ctx.stroke();
    }

    // X-axis date ticks
    ctx.fillStyle = '#5C5C66';
    ctx.font = '10px "JetBrains Mono", monospace';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const maxLabels = width < 480 ? 4 : 7;
    const step = Math.max(1, Math.ceil(coords.length / maxLabels));
    coords.forEach((pt, idx) => {
      if (idx === 0 || idx === coords.length - 1 || idx % step === 0) {
        const clampedX = Math.max(pad.left + 16, Math.min(width - pad.right - 16, pt.x));
        ctx.fillText(pt.label, clampedX, pad.top + plotH + 10);
      }
    });

    // Data points
    coords.forEach((pt, idx) => {
      const isHovered = idx === state.hoveredIdx;
      const radius = isHovered ? 5 : (coords.length <= 25 ? 3 : 2);

      if (isHovered) {
        // Crosshair line
        ctx.save();
        ctx.strokeStyle = 'rgba(255, 138, 61, 0.35)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(pt.x, pad.top);
        ctx.lineTo(pt.x, pad.top + plotH);
        ctx.stroke();
        ctx.restore();

        ctx.beginPath();
        ctx.arc(pt.x, pt.y, 9, 0, Math.PI * 2);
        ctx.fillStyle = 'rgba(255, 138, 61, 0.18)';
        ctx.fill();
      }

      ctx.beginPath();
      ctx.arc(pt.x, pt.y, radius, 0, Math.PI * 2);
      ctx.fillStyle = isHovered ? '#FF8A3D' : '#0E0E12';
      ctx.fill();
      ctx.lineWidth = 1.8;
      ctx.strokeStyle = '#FF8A3D';
      ctx.stroke();
    });
  }

  function updateTooltip(idx) {
    const tooltip = document.getElementById('chartTooltip');
    const stage = document.getElementById('chartStage');
    if (!tooltip || !stage) return;

    if (idx < 0 || idx >= state.chartPoints.length) {
      tooltip.classList.remove('is-visible');
      return;
    }

    const pt = state.chartPoints[idx];
    const isEur = state.chartAxis === 'eur';

    let html = `<div class="tt-date">${escapeHtml(pt.isStart ? 'Точка отсчёта' : fmtDateFull(pt.date))}</div>`;
    html += `<div class="tt-match">${escapeHtml(pt.match)}</div>`;

    if (!pt.isStart) {
      const oddsStr = pt.openOdds ? ` · кэф ${pt.openOdds.toFixed(2)}` : '';
      html += `<div class="tt-pick">${escapeHtml(pt.market)}${escapeHtml(oddsStr)}</div>`;
      const deltaClass = pt.profitEur > 0 ? 'val-pos' : pt.profitEur < 0 ? 'val-neg' : 'val-muted';
      const deltaStr = isEur
        ? fmtSigned(pt.profitEur, 2, ' €')
        : fmtSigned(pt.profitUnits, 2, ' u');

      html += `
        <div class="tt-grid">
          <span>Исход</span><span class="${deltaClass}">${escapeHtml(pt.status)}</span>
          <span>Изменение</span><span class="${deltaClass}">${escapeHtml(deltaStr)}</span>
          <span>Банк</span><span>${pt.bank.toFixed(2)} €</span>
          <span>Профит</span><span>${fmtSigned(pt.units, 2, ' u')}</span>
        </div>`;
    } else {
      html += `
        <div class="tt-grid">
          <span>Банк</span><span>${pt.bank.toFixed(2)} €</span>
          <span>Профит</span><span>${fmtSigned(pt.units, 2, ' u')}</span>
        </div>`;
    }

    tooltip.innerHTML = html;
    tooltip.classList.add('is-visible');

    const stageW = stage.clientWidth;
    const ttW = tooltip.offsetWidth || 220;
    const ttH = tooltip.offsetHeight || 120;

    let left = pt.x + 14;
    if (left + ttW > stageW - 8) {
      left = pt.x - ttW - 14;
    }
    left = Math.max(8, Math.min(stageW - ttW - 8, left));

    let top = pt.y - ttH / 2;
    top = Math.max(8, Math.min(stage.clientHeight - ttH - 8, top));

    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${top}px`;
  }

  function bindChartEvents() {
    const canvas = document.getElementById('equityCanvas');
    if (!canvas) return;

    const findNearest = (clientX) => {
      const rect = canvas.getBoundingClientRect();
      const x = clientX - rect.left;
      let bestIdx = -1;
      let bestDist = Infinity;
      state.chartPoints.forEach((pt, idx) => {
        const d = Math.abs(pt.x - x);
        if (d < bestDist) {
          bestDist = d;
          bestIdx = idx;
        }
      });
      return bestDist <= 42 ? bestIdx : -1;
    };

    const onMove = (clientX) => {
      const idx = findNearest(clientX);
      if (idx !== state.hoveredIdx) {
        state.hoveredIdx = idx;
        renderChart();
        updateTooltip(idx);
      }
    };

    canvas.addEventListener('mousemove', (e) => onMove(e.clientX));
    canvas.addEventListener('mouseleave', () => {
      state.hoveredIdx = -1;
      renderChart();
      updateTooltip(-1);
    });

    canvas.addEventListener('touchstart', (e) => {
      if (e.touches && e.touches[0]) {
        onMove(e.touches[0].clientX);
      }
    }, { passive: true });

    canvas.addEventListener('touchmove', (e) => {
      if (e.touches && e.touches[0]) {
        onMove(e.touches[0].clientX);
      }
    }, { passive: true });

    document.querySelectorAll('[data-range]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.chartRange = btn.dataset.range;
        state.hoveredIdx = -1;
        document.querySelectorAll('[data-range]').forEach((b) =>
          b.classList.toggle('is-active', b === btn)
        );
        renderChart();
        updateTooltip(-1);
      });
    });

    document.querySelectorAll('[data-axis]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.chartAxis = btn.dataset.axis;
        state.hoveredIdx = -1;
        document.querySelectorAll('[data-axis]').forEach((b) =>
          b.classList.toggle('is-active', b === btn)
        );
        renderChart();
        updateTooltip(-1);
      });
    });

    let resizeTimer = null;
    window.addEventListener('resize', () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        renderChart();
        updateTooltip(state.hoveredIdx);
      }, 90);
    });
  }

  /* ---------- Deep Analytics Breakdowns ---------- */
  function groupByTab(tabKey) {
    const groups = new Map();

    state.picks.forEach((p) => {
      if (!isSettled(p.status)) return;

      let key = '';
      if (tabKey === 'sport') key = p.sport;
      else if (tabKey === 'market') key = p.marketType;
      else if (tabKey === 'league') key = `${p.league} (${p.sport})`;
      else if (tabKey === 'month') key = p.date ? p.date.slice(0, 7) : 'unknown';

      if (!groups.has(key)) {
        groups.set(key, {
          key,
          label: tabKey === 'month' ? fmtMonthLabel(p.date) : key,
          count: 0,
          w: 0,
          l: 0,
          v: 0,
          turnover: 0,
          profitEur: 0,
          profitUnits: 0,
          clvSum: 0,
          clvCount: 0
        });
      }

      const g = groups.get(key);
      g.count += 1;
      if (p.status === 'WIN') g.w += 1;
      else if (p.status === 'HALF_WIN') g.w += 0.5;
      else if (p.status === 'LOSS') g.l += 1;
      else if (p.status === 'HALF_LOSS') g.l += 0.5;
      else if (p.status === 'VOID') g.v += 1;

      if (p.status !== 'VOID') g.turnover += p.stake;
      g.profitEur += p.profitEur;
      g.profitUnits += p.profitUnits;

      if (p.clvPct !== null) {
        g.clvSum += p.clvPct;
        g.clvCount += 1;
      }
    });

    const arr = Array.from(groups.values()).map((g) => ({
      ...g,
      roi: g.turnover > 0 ? (g.profitEur / g.turnover) * 100 : 0,
      avgClv: g.clvCount > 0 ? g.clvSum / g.clvCount : null
    }));

    if (tabKey === 'month') {
      arr.sort((a, b) => b.key.localeCompare(a.key));
    } else {
      arr.sort((a, b) => b.count - a.count || b.profitUnits - a.profitUnits);
    }
    return arr;
  }

  function renderBreakdown() {
    const container = document.getElementById('breakdownList');
    if (!container) return;

    const rows = groupByTab(state.activeTab);
    if (!rows.length) {
      container.innerHTML = '<div class="empty-state">Пока нет рассчитанных ставок для этого разреза.</div>';
      return;
    }

    const maxAbsRoi = Math.max(25, ...rows.map((r) => Math.abs(r.roi)));

    container.innerHTML = rows.map((r) => {
      const roiClass = r.roi > 0 ? 'val-pos' : r.roi < 0 ? 'val-neg' : 'val-muted';
      const profClass = r.profitUnits > 0 ? 'val-pos' : r.profitUnits < 0 ? 'val-neg' : 'val-muted';
      const clvClass = r.avgClv === null ? 'val-muted' : r.avgClv > 0 ? 'val-pos' : r.avgClv < 0 ? 'val-neg' : 'val-muted';
      const barClass = r.roi > 0 ? 'is-pos' : r.roi < 0 ? 'is-neg' : 'is-flat';
      const barWidth = Math.max(6, Math.min(100, (Math.abs(r.roi) / maxAbsRoi) * 100));

      const wStr = Number.isInteger(r.w) ? r.w : r.w.toFixed(1);
      const lStr = Number.isInteger(r.l) ? r.l : r.l.toFixed(1);

      return `
        <div class="bd-card">
          <div class="bd-top">
            <span class="bd-name">${escapeHtml(r.label)}</span>
            <span class="bd-count">${r.count} ставок</span>
          </div>
          <div class="bd-metrics">
            <div>
              <span class="bd-m-label">W-L-V</span>
              <span>${wStr}-${lStr}-${r.v}</span>
            </div>
            <div>
              <span class="bd-m-label">ROI</span>
              <span class="${roiClass}">${fmtSigned(r.roi, 1, '%')}</span>
            </div>
            <div>
              <span class="bd-m-label">Профит</span>
              <span class="${profClass}">${fmtSigned(r.profitUnits, 2, ' u')}</span>
            </div>
            <div>
              <span class="bd-m-label">Ср. CLV</span>
              <span class="${clvClass}">${r.avgClv !== null ? fmtSigned(r.avgClv, 2, '%') : '—'}</span>
            </div>
          </div>
          <div class="bd-bar-track">
            <div class="bd-bar-fill ${barClass}" style="width:${barWidth.toFixed(1)}%"></div>
          </div>
        </div>
      `;
    }).join('');
  }

  /* ---------- Ledger Rendering (Desktop Table + Mobile Cards) ---------- */
  function statusBadgeHtml(status) {
    if (status === 'PENDING') {
      return '<span class="status-pill st-pending"><span class="badge-new">NEW</span> В ИГРЕ</span>';
    }
    if (status === 'WIN') return '<span class="status-pill st-win">WIN</span>';
    if (status === 'HALF_WIN') return '<span class="status-pill st-win">½ WIN</span>';
    if (status === 'LOSS') return '<span class="status-pill st-loss">LOSS</span>';
    if (status === 'HALF_LOSS') return '<span class="status-pill st-loss">½ LOSS</span>';
    return '<span class="status-pill st-void">VOID</span>';
  }

  function clvBadgeHtml(clvPct) {
    if (clvPct === null) return '<span class="clv-badge clv-flat">—</span>';
    const cls = clvPct > 0 ? 'clv-pos' : clvPct < 0 ? 'clv-neg' : 'clv-flat';
    return `<span class="clv-badge ${cls}">${fmtSigned(clvPct, 2, '%')}</span>`;
  }

  function pnlHtml(p) {
    if (p.status === 'PENDING') {
      return '<div class="pnl-eur val-accent">Ожидается</div><div class="pnl-u">Ставка ' + p.stake.toFixed(0) + ' €</div>';
    }
    const cls = p.profitEur > 0 ? 'val-pos' : p.profitEur < 0 ? 'val-neg' : 'val-muted';
    return `
      <div class="pnl-eur ${cls}">${fmtSigned(p.profitEur, 2, ' €')}</div>
      <div class="pnl-u">${fmtSigned(p.profitUnits, 2, ' u')}</div>
    `;
  }

  function oddsSubText(p) {
    const parts = [];
    if (p.sharpOdds !== null) parts.push(`Pin ${p.sharpOdds.toFixed(2)}`);
    if (p.closeOdds !== null) parts.push(`Close ${p.closeOdds.toFixed(2)}`);
    return parts.length ? parts.join(' · ') : 'Close —';
  }

  function detailBoxHtml(p) {
    const factors = p.keyFactors.length
      ? `<div class="detail-factors">${p.keyFactors.map((f) => `<span class="factor-chip">${escapeHtml(f)}</span>`).join('')}</div>`
      : '';
    return `
      <div class="detail-box">
        <div class="detail-label">Разбор и факторы выбора</div>
        <p class="detail-text">${escapeHtml(p.reasoning || 'Обоснование отсутствует.')}</p>
        ${factors}
      </div>
    `;
  }

  function getFilteredPicks() {
    const q = state.filterSearch.trim().toLowerCase();

    return [...state.picks]
      .sort((a, b) => {
        if (a.date !== b.date) return b.date.localeCompare(a.date);
        return b.id.localeCompare(a.id);
      })
      .filter((p) => {
        if (state.filterSport !== 'all' && p.sport !== state.filterSport) return false;
        if (state.filterMarket !== 'all' && p.marketType !== state.filterMarket) return false;
        if (state.filterStatus !== 'all') {
          if (state.filterStatus === 'WIN' && !(p.status === 'WIN' || p.status === 'HALF_WIN')) return false;
          else if (state.filterStatus === 'LOSS' && !(p.status === 'LOSS' || p.status === 'HALF_LOSS')) return false;
          else if (state.filterStatus !== 'WIN' && state.filterStatus !== 'LOSS' && p.status !== state.filterStatus) return false;
        }
        if (q) {
          const hay = `${p.match} ${p.league} ${p.sport} ${p.market} ${p.marketType} ${p.bookmaker}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });
  }

  function renderLedger() {
    const filtered = getFilteredPicks();
    document.getElementById('ledgerCount').textContent =
      `Показано: ${filtered.length} из ${state.picks.length}`;

    const tbody = document.getElementById('ledgerBody');
    const cardsEl = document.getElementById('ledgerCards');

    if (!filtered.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty-state">По выбранным фильтрам ставок не найдено.</td></tr>';
      cardsEl.innerHTML = '<div class="empty-state">По выбранным фильтрам ставок не найдено.</div>';
      return;
    }

    // Desktop rows
    tbody.innerHTML = filtered.map((p) => {
      const hasDetails = Boolean(p.reasoning || p.keyFactors.length);
      const isOpen = state.expandedIds.has(p.id);
      const bkSpan = p.bookmaker ? `<span class="odds-bk">${escapeHtml(p.bookmaker)}</span>` : '';

      const mainRow = `
        <tr class="ledger-row ${hasDetails ? 'is-expandable' : ''} ${isOpen ? 'is-open' : ''}" data-pick-id="${escapeHtml(p.id)}">
          <td class="cell-date">
            <div class="date-main">${escapeHtml(fmtDateFull(p.date))}</div>
            <div class="sport-league">${escapeHtml(p.sport)} · ${escapeHtml(p.league)}</div>
          </td>
          <td>
            <div class="match-title">
              ${hasDetails ? '<span class="expand-chevron" aria-hidden="true">▸</span>' : ''}
              <span>${escapeHtml(p.match)}</span>
            </div>
            <div class="bet-line">
              <span class="bet-market-text">${escapeHtml(p.market)}</span>
              <span class="tag">${escapeHtml(p.marketType)}</span>
              <span class="tag tag-scope">${escapeHtml(p.timeScope)}</span>
            </div>
          </td>
          <td class="odds-stack">
            <div class="odds-main">${p.openOdds ? p.openOdds.toFixed(2) : '—'}${bkSpan}</div>
            <div class="odds-sub">${escapeHtml(oddsSubText(p))}</div>
          </td>
          <td>${clvBadgeHtml(p.clvPct)}</td>
          <td class="score-cell">${escapeHtml(p.scoreText)}</td>
          <td>${statusBadgeHtml(p.status)}</td>
          <td class="pnl-cell align-right">${pnlHtml(p)}</td>
        </tr>
      `;

      const detailRow = hasDetails
        ? `<tr class="detail-row ${isOpen ? 'is-open' : ''}" data-detail-for="${escapeHtml(p.id)}"><td colspan="7">${detailBoxHtml(p)}</td></tr>`
        : '';

      return mainRow + detailRow;
    }).join('');

    // Mobile cards
    cardsEl.innerHTML = filtered.map((p) => {
      const hasDetails = Boolean(p.reasoning || p.keyFactors.length);
      const isOpen = state.expandedIds.has(p.id);
      const pnlClass = p.status === 'PENDING'
        ? 'val-accent'
        : p.profitEur > 0 ? 'val-pos' : p.profitEur < 0 ? 'val-neg' : 'val-muted';
      const pnlSummary = p.status === 'PENDING'
        ? `${p.stake.toFixed(0)} €`
        : `${fmtSigned(p.profitEur, 2, ' €')}`;

      return `
        <article class="bet-card ${isOpen ? 'is-open' : ''}" data-pick-id="${escapeHtml(p.id)}">
          <div class="bc-top">
            <span class="bc-meta">${escapeHtml(fmtDateFull(p.date))} · ${escapeHtml(p.sport)} · ${escapeHtml(p.league)}</span>
            ${statusBadgeHtml(p.status)}
          </div>
          <div class="bc-match">${escapeHtml(p.match)}</div>
          <div class="bc-bet-row">
            <span class="bet-market-text">${escapeHtml(p.market)}</span>
            <span class="tag">${escapeHtml(p.marketType)}</span>
            <span class="tag tag-scope">${escapeHtml(p.timeScope)}</span>
          </div>
          <div class="bc-stats">
            <div>
              <span class="bc-stat-label">Кэф</span>
              <span class="bc-stat-val">${p.openOdds ? p.openOdds.toFixed(2) : '—'}</span>
            </div>
            <div>
              <span class="bc-stat-label">Счёт</span>
              <span class="bc-stat-val">${escapeHtml(p.scoreText)}</span>
            </div>
            <div>
              <span class="bc-stat-label">Итог</span>
              <span class="bc-stat-val ${pnlClass}">${escapeHtml(pnlSummary)}</span>
            </div>
          </div>
          <div class="bc-extra-odds">
            <span>${escapeHtml(oddsSubText(p))}${p.bookmaker ? ' · ' + escapeHtml(p.bookmaker) : ''}</span>
            <span>CLV ${clvBadgeHtml(p.clvPct)}</span>
          </div>
          ${hasDetails ? `
            <div class="bc-toggle-hint">
              <span>${isOpen ? 'Скрыть разбор' : 'Показать разбор ставки'}</span>
              <span>${isOpen ? '▴' : '▾'}</span>
            </div>
            <div class="bc-detail">${detailBoxHtml(p)}</div>
          ` : ''}
        </article>
      `;
    }).join('');
  }

  function bindUiEvents() {
    // Breakdown tabs
    document.querySelectorAll('[data-tab]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.activeTab = btn.dataset.tab;
        document.querySelectorAll('[data-tab]').forEach((b) => {
          const active = b === btn;
          b.classList.toggle('is-active', active);
          b.setAttribute('aria-selected', String(active));
        });
        renderBreakdown();
      });
    });

    // Search
    const searchInput = document.getElementById('searchInput');
    if (searchInput) {
      searchInput.addEventListener('input', (e) => {
        state.filterSearch = e.target.value || '';
        renderLedger();
      });
    }

    // Sport filter pills
    document.querySelectorAll('[data-sport]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.filterSport = btn.dataset.sport;
        document.querySelectorAll('[data-sport]').forEach((b) =>
          b.classList.toggle('is-active', b === btn)
        );
        renderLedger();
      });
    });

    // Status filter pills
    document.querySelectorAll('[data-status]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.filterStatus = btn.dataset.status;
        document.querySelectorAll('[data-status]').forEach((b) =>
          b.classList.toggle('is-active', b === btn)
        );
        renderLedger();
      });
    });

    // Market select
    const marketSelect = document.getElementById('marketFilter');
    if (marketSelect) {
      marketSelect.addEventListener('change', (e) => {
        state.filterMarket = e.target.value;
        renderLedger();
      });
    }

    // Expandable rows (desktop & mobile delegation)
    const toggleExpand = (id) => {
      if (!id) return;
      if (state.expandedIds.has(id)) state.expandedIds.delete(id);
      else state.expandedIds.add(id);
      renderLedger();
    };

    document.getElementById('ledgerBody')?.addEventListener('click', (e) => {
      const row = e.target.closest('tr.ledger-row.is-expandable');
      if (row) toggleExpand(row.dataset.pickId);
    });

    document.getElementById('ledgerCards')?.addEventListener('click', (e) => {
      const card = e.target.closest('.bet-card');
      if (card) toggleExpand(card.dataset.pickId);
    });

    // CLV tooltip click toggle for mobile touch
    const clvBtn = document.getElementById('clvInfoBtn');
    if (clvBtn) {
      clvBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        clvBtn.classList.toggle('is-open');
      });
      document.addEventListener('click', () => clvBtn.classList.remove('is-open'));
    }
  }

  function initScrollReveal() {
    const els = document.querySelectorAll('.reveal:not(.is-visible)');
    if (!('IntersectionObserver' in window)) {
      els.forEach((el) => el.classList.add('is-visible'));
      return;
    }
    const io = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add('is-visible');
          io.unobserve(entry.target);
        }
      });
    }, { threshold: 0.08 });
    els.forEach((el) => io.observe(el));
  }

  /* ---------- Bootstrap ---------- */
  async function init() {
    initScrollReveal();
    bindUiEvents();
    bindChartEvents();

    const data = await loadData();
    state.raw = data;
    state.startingBank = toNumber(data.starting_bank, 1000);
    state.flatStake = toNumber(data.flat_stake, 20);

    const rawPicks = Array.isArray(data.picks) ? data.picks : [];
    state.picks = rawPicks.map((p, idx) => normalizePick(p, idx, state.flatStake));

    const summary = computeSummary(state.picks, state.startingBank);
    renderHeaderAndKpis(summary);
    renderChart();
    renderBreakdown();
    renderLedger();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
