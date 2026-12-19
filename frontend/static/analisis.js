/**
 * Vista de Análisis Agrometeorológico — El tiempo en Espadaña
 * Climograma del Año Agrícola + Superávit Hídrico + Intensidad de Lluvia.
 *
 * La estación estuvo meses sin enviar datos: los meses sin cobertura suficiente se muestran como
 * "sin datos" y se excluyen de las comparaciones entre campañas (nunca como 0 mm).
 */

(function () {
    const BASE_PREFIX = window.location.pathname.startsWith("/meteo") ? "/meteo" : "";
    const API_URL = `${BASE_PREFIX}/api/analisis`;
    const CSV_URL = `${BASE_PREFIX}/api/descargar-csv`;

    let analysisData = null;
    let currentMode = "mensual"; // "mensual" | "superavit"
    let compareYearKey = null;
    let climoChart = null;

    const RAIN_BLUE = "#0284c7";
    const RAIN_BLUE_PARTIAL = "rgba(2, 132, 199, 0.35)";
    const PREV_GREY = "#cbd5e1";
    const PREV_GREY_PARTIAL = "rgba(203, 213, 225, 0.5)";

    function fmtNum(val, decimals = 1) {
        if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
        return Number(val).toFixed(decimals).replace(".", ",");
    }

    function fmtPct(frac) {
        return `${Math.round((frac || 0) * 100)} %`;
    }

    function fmtDuration(mins) {
        if (!mins || mins <= 0) return "--";
        const h = Math.floor(mins / 60);
        const m = mins % 60;
        if (h === 0) return `${m} min`;
        if (m === 0) return `${h}h`;
        return `${h}h ${m}m`;
    }

    function showAlert(msg) {
        const el = document.getElementById("analysis-alert");
        if (!el) return;
        el.textContent = msg;
        el.style.display = "block";
    }

    function hideAlert() {
        const el = document.getElementById("analysis-alert");
        if (el) el.style.display = "none";
    }

    function pillClass(slug) {
        if (!slug || slug === "none") return "rain-pill pill-none";
        return `rain-pill pill-${slug}`;
    }

    function minCoverage() {
        const v = analysisData && analysisData.agricultural_years.min_coverage;
        return typeof v === "number" ? v : 0.8;
    }

    // ------------------------------------------------------------------
    // Tabla de periodos
    // ------------------------------------------------------------------
    function renderPeriods(periods) {
        const tbody = document.getElementById("periods-tbody");
        if (!tbody || !periods) return;

        const order = ["today", "yesterday", "last_7d", "last_30d"];
        tbody.innerHTML = order.map((key) => {
            const p = periods[key];
            if (!p) return "";
            const isZero = !p.rain_mm || p.rain_mm <= 0;
            const rainTxt = `${fmtNum(p.rain_mm)} L`;
            const minTxt = p.temp_min !== null && p.temp_min !== undefined
                ? `${p.frost ? '<span class="frost-dot" title="Helada (&le; 0°C)"></span>' : ""}${fmtNum(p.temp_min)}°`
                : "--";
            const maxTxt = p.temp_max !== null && p.temp_max !== undefined
                ? `${fmtNum(p.temp_max)}°`
                : "--";
            const picoTxt = p.max_rate_mmh > 0
                ? `<span class="pico-rate">${fmtNum(p.max_rate_mmh)} L/h</span>`
                : '<span class="pico-zero">—</span>';

            let sub = p.sub || "";
            let warn = "";
            if (p.total_days > 1 && p.known_days < p.total_days) {
                const partial = p.known_days < p.total_days * minCoverage();
                warn = ` <span class="p-warn" title="La estación no envió datos algunos días de este periodo">`
                    + `<i class="fa-solid fa-triangle-exclamation"></i> ${p.known_days}/${p.total_days} días</span>`;
                if (partial) sub = "";
            }

            return `
                <tr>
                    <td class="p-label">${p.label} <span class="p-sub">${sub}</span>${warn}</td>
                    <td class="num mono rain-cell ${isZero ? "zero" : ""}">${rainTxt}</td>
                    <td class="num mono min-cell">${minTxt}</td>
                    <td class="num mono max-cell">${maxTxt}</td>
                    <td class="num mono col-pico">${picoTxt}</td>
                </tr>
            `;
        }).join("");
    }

    // ------------------------------------------------------------------
    // Última lluvia útil
    // ------------------------------------------------------------------
    function renderLastUsefulRain(useful) {
        const daysEl = document.getElementById("useful-days");
        const dateEl = document.getElementById("useful-date");
        const badgeEl = document.getElementById("useful-badge");
        const descEl = document.getElementById("useful-desc");
        const mmEl = document.getElementById("useful-mm");
        const rateEl = document.getElementById("useful-rate");
        const durEl = document.getElementById("useful-duration");

        if (!useful) {
            daysEl.textContent = "Sin datos";
            dateEl.textContent = "";
            badgeEl.textContent = "Sin episodios";
            badgeEl.className = "rain-badge badge-none";
            descEl.textContent = "Aún no hay días registrados con ≥ 2 L/m².";
            mmEl.textContent = "--";
            rateEl.textContent = "--";
            durEl.textContent = "--";
            return;
        }

        if (useful.days_ago === 0) {
            daysEl.textContent = "Hoy";
        } else if (useful.days_ago === 1) {
            daysEl.textContent = "Ayer";
        } else {
            daysEl.textContent = `Hace ${useful.days_ago}d`;
        }
        dateEl.textContent = useful.date_short || useful.date;
        badgeEl.textContent = useful.label || "Lluvia";
        badgeEl.className = `rain-badge badge-${useful.slug || "lluvia"}`;
        descEl.textContent = useful.description || "";
        mmEl.textContent = `${useful.estimated ? "≈ " : ""}${fmtNum(useful.rain_mm)} L/m²`;
        rateEl.textContent = useful.max_rate_mmh > 0 ? `${fmtNum(useful.max_rate_mmh)} L/h` : "--";
        durEl.textContent = fmtDuration(useful.duration_min);
    }

    // ------------------------------------------------------------------
    // Intensidad
    // ------------------------------------------------------------------
    function renderIntensity(intensity) {
        if (!intensity) return;

        const dot = document.getElementById("intensity-live-dot");
        const curVal = document.getElementById("intensity-current-val");
        const curPill = document.getElementById("intensity-current-pill");
        const curDesc = document.getElementById("intensity-current-desc");
        const todayVal = document.getElementById("intensity-today-val");
        const todayPill = document.getElementById("intensity-today-pill");
        const sub7d = document.getElementById("intensity-7d-sub");

        if (dot) {
            dot.classList.toggle("active", Boolean(intensity.is_raining));
        }
        curVal.textContent = `${fmtNum(intensity.current_mmh)} L/h`;
        curPill.textContent = intensity.current_label || "Sin lluvia";
        curPill.className = pillClass(intensity.current_slug);
        curDesc.textContent = intensity.is_raining
            ? `${intensity.current_description} (últimos 30 min)`
            : "Sin lluvia activa en los últimos 30 min";

        todayVal.textContent = `${fmtNum(intensity.today_max_mmh)} L/h`;
        todayPill.textContent = intensity.today_max_label || "Sin lluvia";
        todayPill.className = pillClass(intensity.today_max_slug);

        const max7 = intensity.last_7d_max_mmh > 0
            ? `${fmtNum(intensity.last_7d_max_mmh)} L/h (${intensity.last_7d_max_label})`
            : "Sin lluvia";
        sub7d.textContent = `Máx. últimos 7 días: ${max7}`;

        // Resaltar nivel activo en la escala de campo (prioriza actual, si no máx de hoy)
        const activeSlug = intensity.is_raining
            ? intensity.current_slug
            : (intensity.today_max_mmh > 0 ? intensity.today_max_slug : null);
        document.querySelectorAll("#rain-scale-chips .scale-chip").forEach((chip) => {
            chip.classList.toggle("active", chip.dataset.slug === activeSlug);
        });
    }

    // ------------------------------------------------------------------
    // Campañas, cobertura y comparabilidad
    // ------------------------------------------------------------------
    function setupCompareSelector(ag) {
        const select = document.getElementById("compare-year");
        if (!select || !ag) return;

        const others = (ag.available_years || []).filter((y) => y !== ag.current_year);
        select.innerHTML = "";

        if (others.length === 0) {
            const opt = document.createElement("option");
            opt.value = "";
            opt.textContent = "Sin campañas previas";
            select.appendChild(opt);
            select.disabled = true;
            compareYearKey = null;
            return;
        }

        select.disabled = false;
        others.forEach((y) => {
            const opt = document.createElement("option");
            opt.value = y;
            opt.textContent = `Comparar vs ${y}`;
            select.appendChild(opt);
        });

        compareYearKey = others[0];
        select.value = compareYearKey;
    }

    function monthHasData(year, i) {
        return year.rain_monthly[i] !== null && year.rain_monthly[i] !== undefined;
    }

    function monthIsComplete(year, i) {
        return monthHasData(year, i) && (year.rain_coverage[i] || 0) >= minCoverage();
    }

    /** Meses (0..11) hasta el actual en los que ambas campañas tienen datos suficientes. */
    function comparableMonths(ag, cur, prev) {
        return Array.from({ length: 12 }, (_, i) =>
            i <= ag.current_month_index && monthIsComplete(cur, i) && (!prev || monthIsComplete(prev, i))
        );
    }

    function renderKpis(ag) {
        const cur = ag.years[ag.current_year];
        const prev = compareYearKey ? ag.years[compareYearKey] : null;
        const rainEl = document.getElementById("kpi-rain");
        const tempEl = document.getElementById("kpi-temp");
        const frostEl = document.getElementById("kpi-frost");
        if (!cur) return;

        const min = minCoverage();
        const curRainOk = cur.ytd_rain_coverage >= min;
        const prevRainOk = prev ? prev.ytd_rain_coverage >= min : false;
        const curTempOk = cur.ytd_temp_coverage >= min;
        const prevTempOk = prev ? prev.ytd_temp_coverage >= min : false;

        // Lluvia de la campaña (1 oct -> hoy)
        let rainDiff = "";
        if (prev && curRainOk && prevRainOk) {
            const diff = cur.ytd_rain - prev.ytd_rain;
            const sign = diff >= 0 ? "+" : "";
            rainDiff = `<span class="k-diff ${diff >= 0 ? "pos" : "neg"}">${sign}${fmtNum(diff)} L</span>`;
        } else if (prev) {
            rainDiff = `<span class="k-diff warn" title="${compareYearKey}: datos de ${fmtPct(prev.ytd_rain_coverage)} de los días">`
                + "sin base comparable</span>";
        }
        const rainNote = curRainOk
            ? ""
            : ` <span class="k-diff warn" title="Datos de ${fmtPct(cur.ytd_rain_coverage)} de los días">parcial</span>`;
        rainEl.innerHTML = `${fmtNum(cur.ytd_rain)} L/m²${rainNote} ${rainDiff}`;

        // Temperatura media
        if (cur.ytd_temp_mean === null || cur.ytd_temp_mean === undefined) {
            tempEl.textContent = "--";
        } else {
            let diff = "";
            if (prev && curTempOk && prevTempOk && prev.ytd_temp_mean !== null) {
                const d = cur.ytd_temp_mean - prev.ytd_temp_mean;
                diff = `<span class="k-diff neutral">${d >= 0 ? "+" : ""}${fmtNum(d)} °C</span>`;
            } else if (prev) {
                diff = '<span class="k-diff warn">sin base comparable</span>';
            }
            const note = curTempOk
                ? ""
                : ` <span class="k-diff warn" title="Datos de ${fmtPct(cur.ytd_temp_coverage)} de los días">parcial</span>`;
            tempEl.innerHTML = `${fmtNum(cur.ytd_temp_mean)} °C${note} ${diff}`;
        }

        // Días de helada
        const prevFrost = prev
            ? (prevTempOk ? `<span class="k-diff neutral">(ant. ${prev.ytd_frost_days})</span>`
                          : '<span class="k-diff warn" title="Campaña anterior sin datos suficientes">(ant. n/d)</span>')
            : "";
        const frostNote = curTempOk ? "" : ' <span class="k-diff warn">≥</span>';
        frostEl.innerHTML = `${frostNote}${cur.ytd_frost_days} días ${prevFrost}`;
    }

    function renderNote(ag, cur, prev, comparable) {
        const el = document.getElementById("climo-note");
        if (!el) return;
        const lines = [];

        const excluded = [];
        for (let i = 0; i <= ag.current_month_index; i++) {
            if (comparable[i]) continue;
            const c = cur.rain_coverage[i] || 0;
            const p = prev ? (prev.rain_coverage[i] || 0) : null;
            if (currentMode === "superavit" && prev) {
                excluded.push(`${ag.months[i]} (${fmtPct(c)} / ${fmtPct(p)})`);
            } else if (c < minCoverage()) {
                excluded.push(`${ag.months[i]} (${c > 0 ? fmtPct(c) : "sin datos"})`);
            }
        }
        if (currentMode === "superavit" && prev) {
            if (excluded.length) {
                lines.push(`<strong>Meses excluidos por falta de datos</strong> (campaña actual / ${compareYearKey}): ${excluded.join(", ")}.`);
            }
            if (!comparable.some(Boolean)) {
                lines.push("No hay ningún mes con datos suficientes en ambas campañas todavía.");
            }
        } else if (excluded.length) {
            lines.push(`<strong>Datos incompletos</strong> en ${ag.current_year}: ${excluded.join(", ")}. `
                + "Las barras claras indican meses parciales.");
        }

        el.innerHTML = lines.length
            ? `<i class="fa-solid fa-circle-info"></i><span>${lines.join(" ")}</span>`
            : "";
        el.style.display = lines.length ? "flex" : "none";
    }

    function renderLegend(ag) {
        const legendEl = document.getElementById("climo-legend");
        if (!legendEl) return;

        const curLabel = ag.current_year;
        const cmpLabel = compareYearKey;

        if (currentMode === "mensual") {
            legendEl.innerHTML = `
                <span><i class="lg-bar" style="background:${RAIN_BLUE}"></i> Lluvia ${curLabel}</span>
                ${cmpLabel ? `<span><i class="lg-bar" style="background:${PREV_GREY}"></i> Lluvia ${cmpLabel}</span>` : ""}
                <span><i class="lg-bar" style="background:${RAIN_BLUE_PARTIAL}"></i> Mes con datos parciales</span>
                <span><i class="lg-line" style="background:#ea580c"></i> Tª Máx ${curLabel}</span>
                <span><i class="lg-line" style="background:#0369a1"></i> Tª Mín ${curLabel}</span>
                ${cmpLabel ? `<span><i class="lg-line-dash"></i> Tª Media ${cmpLabel}</span>` : ""}
            `;
        } else {
            legendEl.innerHTML = `
                <span><i class="lg-line" style="background:${RAIN_BLUE}"></i> Acumulada ${curLabel}</span>
                ${cmpLabel ? `<span><i class="lg-line-dash" style="border-color:#1e3a2b"></i> Acumulada ${cmpLabel}</span>` : ""}
                ${cmpLabel ? `<span><i class="lg-bar" style="background:rgba(22,163,74,0.35)"></i> Superávit de agua</span>` : ""}
                ${cmpLabel ? `<span><i class="lg-bar" style="background:rgba(217,119,6,0.35)"></i> Déficit de agua</span>` : ""}
                <span><i class="lg-line" style="background:#ea580c"></i> Tª Media ${curLabel}</span>
                ${cmpLabel ? `<span><i class="lg-line-dash" style="border-color:#f59e0b"></i> Tª Media ${cmpLabel}</span>` : ""}
            `;
        }
    }

    /** Acumulado solo sobre los meses comparables; el resto queda como hueco (null). */
    function cumulativeOver(year, comparable) {
        let running = 0;
        return year.rain_monthly.map((v, i) => {
            if (!comparable[i]) return null;
            running += v || 0;
            return Math.round(running * 10) / 10;
        });
    }

    function barColors(year, full, partial) {
        return year.rain_monthly.map((_, i) => (monthIsComplete(year, i) ? full : partial));
    }

    // ------------------------------------------------------------------
    // Climograma / Superávit
    // ------------------------------------------------------------------
    function renderClimograma() {
        if (!analysisData || typeof Chart === "undefined") return;
        const ag = analysisData.agricultural_years;
        if (!ag) return;

        const cur = ag.years[ag.current_year];
        const prev = compareYearKey ? ag.years[compareYearKey] : null;
        if (!cur) return;

        const titleEl = document.getElementById("climo-title");
        const subEl = document.getElementById("climo-subtitle");
        const comparable = comparableMonths(ag, cur, prev);

        if (currentMode === "mensual") {
            titleEl.textContent = `Climograma del Año Agrícola (${ag.current_year})`;
            subEl.textContent = prev
                ? `Lluvia mensual (barras) y temperatura mín/máx (líneas) frente a ${compareYearKey}`
                : "Lluvia mensual (barras) y temperatura mín/máx (líneas) de la campaña actual";
        } else {
            titleEl.textContent = `Superávit / Déficit Hídrico (${ag.current_year})`;
            subEl.textContent = prev
                ? `Lluvia acumulada solo en meses con datos en ambas campañas (verde = más agua que ${compareYearKey}, ámbar = menos)`
                : "Evolución acumulada de lluvia y temperatura media desde el 1 de octubre";
        }

        renderKpis(ag);
        renderLegend(ag);
        renderNote(ag, cur, prev, comparable);

        const canvas = document.getElementById("climoChart");
        if (!canvas) return;
        if (climoChart) {
            climoChart.destroy();
            climoChart = null;
        }

        const datasets = [];
        if (currentMode === "mensual") {
            datasets.push({
                type: "bar",
                label: `Lluvia ${ag.current_year}`,
                data: cur.rain_monthly,
                coverage: cur.rain_coverage,
                backgroundColor: barColors(cur, RAIN_BLUE, RAIN_BLUE_PARTIAL),
                borderRadius: 5,
                yAxisID: "yRain",
                order: 2,
            });
            if (prev) {
                datasets.push({
                    type: "bar",
                    label: `Lluvia ${compareYearKey}`,
                    data: prev.rain_monthly,
                    coverage: prev.rain_coverage,
                    backgroundColor: barColors(prev, PREV_GREY, PREV_GREY_PARTIAL),
                    borderRadius: 5,
                    yAxisID: "yRain",
                    order: 3,
                });
            }
            datasets.push(
                {
                    type: "line",
                    label: `Tª Máx ${ag.current_year}`,
                    data: cur.temp_max,
                    borderColor: "#ea580c",
                    backgroundColor: "#ea580c",
                    borderWidth: 2.5,
                    pointRadius: 4,
                    tension: 0.3,
                    yAxisID: "yTemp",
                    order: 1,
                },
                {
                    type: "line",
                    label: `Tª Mín ${ag.current_year}`,
                    data: cur.temp_min,
                    borderColor: "#0369a1",
                    backgroundColor: "#0369a1",
                    borderWidth: 2,
                    pointRadius: 3.5,
                    tension: 0.3,
                    yAxisID: "yTemp",
                    order: 1,
                }
            );
            if (prev) {
                datasets.push({
                    type: "line",
                    label: `Tª Media ${compareYearKey}`,
                    data: prev.temp_mean,
                    borderColor: "#64748b",
                    borderWidth: 1.8,
                    borderDash: [5, 4],
                    pointRadius: 0,
                    tension: 0.3,
                    yAxisID: "yTemp",
                    order: 1,
                });
            }
        } else {
            datasets.push({
                type: "line",
                label: `Acumulada ${ag.current_year}`,
                data: cumulativeOver(cur, comparable),
                borderColor: RAIN_BLUE,
                backgroundColor: "rgba(2, 132, 199, 0.12)",
                borderWidth: 3,
                pointRadius: 4,
                pointBackgroundColor: RAIN_BLUE,
                tension: 0.25,
                spanGaps: false,
                yAxisID: "yRain",
                fill: prev
                    ? { target: 1, above: "rgba(22, 163, 74, 0.24)", below: "rgba(217, 119, 6, 0.24)" }
                    : true,
            });
            if (prev) {
                datasets.push({
                    type: "line",
                    label: `Acumulada ${compareYearKey}`,
                    data: cumulativeOver(prev, comparable),
                    borderColor: "#1e3a2b",
                    borderWidth: 2,
                    borderDash: [5, 4],
                    pointRadius: 2,
                    tension: 0.25,
                    spanGaps: false,
                    yAxisID: "yRain",
                    fill: false,
                });
            }
            datasets.push({
                type: "line",
                label: `Tª Media ${ag.current_year}`,
                data: cur.temp_mean,
                borderColor: "#ea580c",
                borderWidth: 2.5,
                pointRadius: 3.5,
                tension: 0.3,
                yAxisID: "yTemp",
            });
            if (prev) {
                datasets.push({
                    type: "line",
                    label: `Tª Media ${compareYearKey}`,
                    data: prev.temp_mean,
                    borderColor: "#f59e0b",
                    borderWidth: 1.8,
                    borderDash: [4, 4],
                    pointRadius: 0,
                    tension: 0.3,
                    yAxisID: "yTemp",
                });
            }
        }

        Chart.defaults.font.family = "'Inter', sans-serif";
        Chart.defaults.color = "#64748b";

        climoChart = new Chart(canvas, {
            data: { labels: ag.months, datasets },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { mode: "index", intersect: false },
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        backgroundColor: "#0f172a",
                        padding: 10,
                        callbacks: {
                            label: (ctx) => {
                                if (ctx.parsed.y === null || ctx.parsed.y === undefined) return null;
                                const isTemp = ctx.dataset.yAxisID === "yTemp";
                                const unit = isTemp ? " °C" : " L/m²";
                                let text = `${ctx.dataset.label}: ${fmtNum(ctx.parsed.y)}${unit}`;
                                const cov = ctx.dataset.coverage;
                                if (cov && cov[ctx.dataIndex] !== null && cov[ctx.dataIndex] < minCoverage()) {
                                    text += ` (datos de ${fmtPct(cov[ctx.dataIndex])} de los días)`;
                                }
                                return text;
                            },
                        },
                    },
                },
                scales: {
                    x: { grid: { display: false } },
                    yRain: {
                        type: "linear",
                        position: "left",
                        beginAtZero: true,
                        grid: { color: "#f1f5f9" },
                        ticks: { color: "#0369a1", callback: (v) => `${v} L` },
                    },
                    yTemp: {
                        type: "linear",
                        position: "right",
                        grid: { drawOnChartArea: false },
                        ticks: { color: "#ea580c", callback: (v) => `${v}°C` },
                    },
                },
            },
        });
    }

    function bindEvents() {
        document.querySelectorAll("#mode-switch button").forEach((btn) => {
            btn.addEventListener("click", () => {
                document.querySelectorAll("#mode-switch button").forEach((b) => {
                    b.classList.remove("active");
                    b.setAttribute("aria-selected", "false");
                });
                btn.classList.add("active");
                btn.setAttribute("aria-selected", "true");
                currentMode = btn.dataset.mode;
                renderClimograma();
            });
        });

        const select = document.getElementById("compare-year");
        if (select) {
            select.addEventListener("change", (e) => {
                compareYearKey = e.target.value || null;
                renderClimograma();
            });
        }

        const dlBtn = document.getElementById("download-btn");
        if (dlBtn) {
            dlBtn.href = CSV_URL;
        }
    }

    async function loadAnalysis() {
        try {
            const res = await fetch(API_URL);
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            analysisData = await res.json();
            hideAlert();
            renderPeriods(analysisData.periods);
            renderLastUsefulRain(analysisData.last_useful_rain);
            renderIntensity(analysisData.intensity);
            setupCompareSelector(analysisData.agricultural_years);
            renderClimograma();
        } catch (err) {
            console.error("[Análisis] Error cargando datos:", err);
            showAlert("No se pudieron cargar los datos de análisis de la estación. Inténtalo de nuevo en unos segundos.");
        }
    }

    document.addEventListener("DOMContentLoaded", () => {
        bindEvents();
        loadAnalysis();
    });
})();
