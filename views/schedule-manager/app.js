/**
 * 智能课表与日程管家 - 前端视图脚本 (views/schedule-manager/app.js)
 * 严格遵循 AstrBot 插件可视化视图安全与主题规范：
 * 1. 通过 window.AstrBotPluginView Bridge SDK 与后端 API 通信，禁止直接访问父窗口 DOM。
 * 2. 监听 window.AstrBotPluginView.onContext() 动态切换亮/暗色 CSS 变量。
 */

const PALETTE = [
  "#5B5BD6",
  "#0EA5E9",
  "#10B981",
  "#F59E0B",
  "#EC4899",
  "#8B5CF6",
  "#EF4444",
  "#14B8A6",
  "#F97316",
  "#3B82F6",
];

function hexToRgbTriplet(hex) {
  const clean = String(hex || "").trim().replace(/^#/, "");
  if (/^[0-9a-fA-F]{3}$/.test(clean)) {
    const r = parseInt(clean[0] + clean[0], 16);
    const g = parseInt(clean[1] + clean[1], 16);
    const b = parseInt(clean[2] + clean[2], 16);
    return `${r}, ${g}, ${b}`;
  }
  if (/^[0-9a-fA-F]{6}$/.test(clean)) {
    const r = parseInt(clean.slice(0, 2), 16);
    const g = parseInt(clean.slice(2, 4), 16);
    const b = parseInt(clean.slice(4, 6), 16);
    return `${r}, ${g}, ${b}`;
  }
  return "91, 91, 214";
}

const WEEKDAY_NAMES = ["", "周一", "周二", "周三", "周四", "周五", "周六", "周日"];

const DEFAULT_PERIOD_TIMES = {
  "1": { start: "08:00", end: "08:45" },
  "2": { start: "08:55", end: "09:40" },
  "3": { start: "10:00", end: "10:45" },
  "4": { start: "10:55", end: "11:40" },
  "5": { start: "14:00", end: "14:45" },
  "6": { start: "14:55", end: "15:40" },
  "7": { start: "16:00", end: "16:45" },
  "8": { start: "16:55", end: "17:40" },
  "9": { start: "19:00", end: "19:45" },
  "10": { start: "19:55", end: "20:40" },
  "11": { start: "20:50", end: "21:35" },
  "12": { start: "21:45", end: "22:30" },
};

// 全局状态
const state = {
  config: {
    semester_name: "2026-2027第一学期",
    start_date: "2026-09-07",
    total_weeks: 20,
    enable_reminder: false,
    remind_advance_minutes: 15,
    period_times: { ...DEFAULT_PERIOD_TIMES },
  },
  courses: [],
  events: [],
  currentWeek: 1,
  selectedWeek: 1,
  eventsSortDesc: true,
  editingPeriodsDraft: {},
  activeProfileId: "default",
  profiles: [{ id: "default", name: "默认课表", course_count: 0, is_active: true }],
  slotFocusedCourseId: {},
  todayDate: formatDateYMD(new Date()),
  dayOverview: null,
  memos: [],
  dailyTasks: [],
  trash: [],
  todayCompletedExpanded: false,
  emptyTrashConfirmTimer: null,
  logFilter: "all",
  logPage: 1,
  logPageSize: 10,
  expandedLogKeys: new Set(),
  clearLogsConfirmTimer: null,
  availableProviders: [],
  settings: {
    enable_proactive_reminder: false,
    enable_context_banner: true,
    enable_course_reminders: true,
    enable_schedule_reminders: true,
    enable_daily_task_reminders: true,
    default_course_advance_min: 30,
    default_schedule_advance_min: 30,
    quiet_hours: "00:30-08:00",
    mute_hard_reminders_in_quiet: false,
    pause_jev_during_busy: true,
    enable_jev_sentinel: true,
    jev_provider_id: "",
    jev_protocol: "auto",
    jev_threshold: 0.65,
    jev_fallback_to_main_llm: false,
    jev_api_base: "",
    jev_model: "",
    has_jev_api_key: false,
    jev_api_key_masked: "",
    jev_check_interval_min: 45,
    jev_timeout_sec: 25,
    jev_context_turns: 4,
    chat_cooldown_hours: 3.0,
    max_daily_proactive: 0,
    trash_retention_days: 7,
    wakeup_mode: "auto",
    health_integration_enabled: false,
    health_snapshot_path: "",
    health_snapshot_ttl_min: 240,
    health_rest_dnd_enabled: true,
    health_consumed_retention_days: 7,
  },
  clearJevKeyPending: false,
  settingsBaseline: null,
  sessionState: { active_umo: "", pinned_umo: "", target_umo: "", sessions: {}, jev_logs: [] },
  proactiveRunning: false,
  jevMode: { mode: "unconfigured", label: "检测中..." },
  wakeupModeInfo: null,
  healthStatus: null,
  advanceSync: null,
  eventFilter: "all",
};

function parseAdvanceMinutes(raw, fallback = 30) {
  const num = parseInt(String(raw ?? "").trim(), 10);
  if (isNaN(num)) return fallback;
  return Math.max(0, Math.min(180, num));
}

// ==================== Bridge SDK 封装 ====================

const PLUGIN_NAME = "astrbot_plugin_mindful_mate";

function getBridge() {
  return window.AstrBotPluginView || window.AstrBotPluginPage || null;
}

/**
 * 等待 Bridge SDK 注入就绪（最多等待 800ms）
 */
async function waitForBridge(timeoutMs = 800) {
  let b = getBridge();
  if (b) return b;
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    await new Promise((r) => setTimeout(r, 40));
    b = getBridge();
    if (b) return b;
  }
  return null;
}

/**
 * 统一通过 window.AstrBotPluginView 调用后端 API
 * 1. 优先使用 window.AstrBotPluginView / window.AstrBotPluginPage Bridge SDK
 * 2. 若宿主环境未及时暴露 Bridge 对象，自动回退到同源 Dashboard 插件网关 (/api/plug/astrbot_plugin_mindful_mate/<endpoint>)
 */
async function callBridgeApi(endpoint, method = "GET", payload = null) {
  const bridge = await waitForBridge(400);
  const cleanEndpoint = String(endpoint).replace(/^\/+/, "");
  const upperMethod = String(method).toUpperCase();

  if (bridge) {
    if (upperMethod === "GET" && typeof bridge.apiGet === "function") {
      return await bridge.apiGet(cleanEndpoint, payload || undefined);
    }
    if (upperMethod === "POST" && typeof bridge.apiPost === "function") {
      return await bridge.apiPost(cleanEndpoint, payload || {});
    }
    if (typeof bridge.request === "function") {
      return await bridge.request(cleanEndpoint, {
        method: upperMethod,
        body: payload,
        data: payload,
      });
    }
  }

  // 同源 HTTP 网关回退（兼容直接访问或 Bridge 延迟挂载场景）
  const fallbackUrls = [
    `/api/plug/${PLUGIN_NAME}/${cleanEndpoint}`,
    `/api/v1/plugins/extensions/${PLUGIN_NAME}/${cleanEndpoint}`,
    `/${PLUGIN_NAME}/${cleanEndpoint}`,
  ];

  const headers = { "Content-Type": "application/json" };
  try {
    const token = localStorage.getItem("token") || localStorage.getItem("astrbot_token");
    if (token) {
      headers["Authorization"] = token.startsWith("Bearer ") ? token : `Bearer ${token}`;
    }
  } catch (_) {
    // 受限 sandbox iframe 下忽略 localStorage 访问异常
  }

  let lastError = null;
  for (const url of fallbackUrls) {
    try {
      const fetchOpts = {
        method: upperMethod,
        headers,
        credentials: "include",
      };
      if (upperMethod !== "GET" && payload !== null) {
        fetchOpts.body = JSON.stringify(payload);
      }
      const resp = await fetch(url, fetchOpts);
      if (resp.status === 404) {
        continue;
      }
      const data = await resp.json();
      if (!resp.ok || data?.status === "error") {
        throw new Error(data?.message || `HTTP ${resp.status}`);
      }
      return data;
    } catch (err) {
      lastError = err;
    }
  }

  throw lastError || new Error("请求后端接口失败，请确认插件已在 AstrBot 中启用");
}

function applyThemeFromContext(ctx) {
  if (!ctx || typeof ctx !== "object") return;
  let theme = ctx.theme || ctx.colorMode || ctx.mode || "";
  if (typeof ctx.isDark === "boolean") {
    theme = ctx.isDark ? "dark" : "light";
  }
  const normalized = String(theme).toLowerCase().includes("dark") ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", normalized);
}

// ==================== 工具函数 ====================

function showToast(message, type = "info") {
  const container = document.getElementById("toastContainer");
  if (!container) return;
  const item = document.createElement("div");
  item.className = `toast-item ${type}`;
  item.textContent = message;
  container.appendChild(item);
  setTimeout(() => {
    item.remove();
  }, 3200);
}

function formatDateYMD(dateObj) {
  const y = dateObj.getFullYear();
  const m = String(dateObj.getMonth() + 1).padStart(2, "0");
  const d = String(dateObj.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

function parseDateYMD(ymdStr) {
  if (!ymdStr) return new Date();
  const parts = String(ymdStr).split("-").map(Number);
  if (parts.length !== 3 || parts.some(isNaN)) return new Date();
  return new Date(parts[0], parts[1] - 1, parts[2]);
}

function getSortedPeriodNumbers(periodTimesObj) {
  const pt = periodTimesObj || state.config.period_times || DEFAULT_PERIOD_TIMES;
  const nums = Object.keys(pt)
    .map((k) => parseInt(k, 10))
    .filter((n) => !isNaN(n) && n >= 1);
  nums.sort((a, b) => a - b);
  return nums.length ? nums : [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12];
}

function formatWeeksSummary(weeks) {
  if (!Array.isArray(weeks) || weeks.length === 0) return "";
  const sorted = [...new Set(weeks.map(Number))].sort((a, b) => a - b);
  if (sorted.length === 1) return `第${sorted[0]}周`;

  const minW = sorted[0];
  const maxW = sorted[sorted.length - 1];
  const isAllOdd = sorted.every((w) => w % 2 === 1);
  const isAllEven = sorted.every((w) => w % 2 === 0);

  const expectedOddCount = Math.floor((maxW - minW) / 2) + 1;
  if (isAllOdd && sorted.length === expectedOddCount && sorted.length >= 3) {
    return `${minW}-${maxW}单周`;
  }
  if (isAllEven && sorted.length === expectedOddCount && sorted.length >= 3) {
    return `${minW}-${maxW}双周`;
  }

  // 合并连续区间
  const ranges = [];
  let start = sorted[0];
  let prev = sorted[0];
  for (let i = 1; i < sorted.length; i++) {
    if (sorted[i] === prev + 1) {
      prev = sorted[i];
    } else {
      ranges.push(start === prev ? `${start}` : `${start}-${prev}`);
      start = sorted[i];
      prev = sorted[i];
    }
  }
  ranges.push(start === prev ? `${start}` : `${start}-${prev}`);
  return `${ranges.join(",")}周`;
}

// ==================== 数据加载与同步 ====================

async function loadOverview(preserveSelectedWeek = false) {
  try {
    const res = await callBridgeApi("overview", "GET");
    const payload = res?.data && res.data.config ? res.data : res;
    if (payload && payload.config) {
      state.config = payload.config;
    }
    if (payload && Array.isArray(payload.courses)) {
      state.courses = payload.courses;
    }
    if (payload && typeof payload.current_week === "number") {
      state.currentWeek = payload.current_week;
    }
    if (payload && Array.isArray(payload.profiles)) {
      state.profiles = payload.profiles;
    }
    if (payload && payload.active_profile_id) {
      state.activeProfileId = payload.active_profile_id;
    }
    if (payload && payload.today_overview) {
      if (state.todayDate === formatDateYMD(new Date())) {
        state.dayOverview = payload.today_overview;
      }
    }
    if (payload && Array.isArray(payload.memos)) {
      state.memos = payload.memos;
    }
    if (payload && Array.isArray(payload.daily_tasks)) {
      state.dailyTasks = payload.daily_tasks;
    }
    if (payload && Array.isArray(payload.trash)) {
      state.trash = payload.trash;
    }
    if (payload && Array.isArray(payload.available_providers)) {
      state.availableProviders = payload.available_providers;
    }
    if (payload && payload.settings) {
      state.settings = { ...state.settings, ...payload.settings };
    }
    if (payload && payload.session_state) {
      state.sessionState = payload.session_state;
    }
    if (payload && typeof payload.proactive_running === "boolean") {
      state.proactiveRunning = payload.proactive_running;
    }
    if (payload && payload.jev_mode) {
      state.jevMode = payload.jev_mode;
    }
    if (payload && payload.wakeup_mode_info) {
      state.wakeupModeInfo = payload.wakeup_mode_info;
    }
    if (payload && payload.health_status) {
      state.healthStatus = payload.health_status;
    }
    if (payload && payload.advance_sync) {
      state.advanceSync = payload.advance_sync;
    }
    const totalW = Math.max(1, Number(state.config.total_weeks) || 20);
    if (!preserveSelectedWeek) {
      state.selectedWeek = Math.min(Math.max(1, state.currentWeek), totalW);
    } else {
      state.selectedWeek = Math.min(Math.max(1, state.selectedWeek), totalW);
    }

    renderTopbar();
    renderProfilesList();
    renderScheduleGrid();
    renderAllCoursesList();
    renderTodayView();
    renderMemosLists();
    renderDailyTasksLists();
    renderTrashList();
    renderProactiveTab();
    populateTargetCoursesSelect();
  } catch (err) {
    console.error("加载 overview 失败:", err);
    showToast(`加载课表数据失败: ${err.message || err}`, "error");
    renderTopbar();
    renderScheduleGrid();
    renderAllCoursesList();
  }
}

async function loadEvents() {
  try {
    const res = await callBridgeApi("events", "GET");
    const payload = res?.data && Array.isArray(res.data.events) ? res.data : res;
    if (payload && Array.isArray(payload.events)) {
      state.events = payload.events;
    }
    if (payload && payload.advance_sync) {
      state.advanceSync = payload.advance_sync;
    }
    renderScheduleGrid();
    renderEventsList();
    renderAdvanceSyncStatus();
  } catch (err) {
    console.error("加载 events 失败:", err);
    showToast(`加载临时日程失败: ${err.message || err}`, "error");
    renderEventsList();
  }
}

// ==================== 顶部栏渲染 ====================

function renderTopbar() {
  const semesterTitleEl = document.getElementById("semesterTitle");
  const currentWeekBadgeEl = document.getElementById("currentWeekBadge");
  const courseCountBadgeEl = document.getElementById("courseCountBadge");
  const weekSelectEl = document.getElementById("weekSelect");

  if (semesterTitleEl) {
    semesterTitleEl.textContent = state.config.semester_name || "未命名学期";
  }

  const uniqueCourseCount = new Set(
    state.courses.map((c) => (c.name || "").trim()).filter(Boolean)
  ).size;

  // 渲染课表档案切换下拉框
  const profileSelectEl = document.getElementById("profileSelect");
  if (profileSelectEl && Array.isArray(state.profiles)) {
    profileSelectEl.innerHTML = "";
    for (const p of state.profiles) {
      const isCurProf = p.id === state.activeProfileId || p.is_active;
      const pCount = isCurProf ? uniqueCourseCount : p.course_count ?? 0;
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = `🗂️ ${p.name} (${pCount}门课)`;
      if (isCurProf) {
        opt.selected = true;
      }
      profileSelectEl.appendChild(opt);
    }
  }

  const totalW = Math.max(1, Number(state.config.total_weeks) || 20);
  const cw = state.currentWeek;
  const parity = cw % 2 === 1 ? "单周" : "双周";
  if (currentWeekBadgeEl) {
    if (cw < 1) {
      currentWeekBadgeEl.textContent = `未开学`;
    } else if (cw > totalW) {
      currentWeekBadgeEl.textContent = `已结课 (${cw}/${totalW}周)`;
    } else {
      currentWeekBadgeEl.textContent = `第 ${cw} 周 (${parity})`;
    }
  }

  if (courseCountBadgeEl) {
    courseCountBadgeEl.textContent =
      uniqueCourseCount !== state.courses.length
        ? `${uniqueCourseCount} 门课 / ${state.courses.length} 时段`
        : `${uniqueCourseCount} 门课程`;
  }

  const syncModPill = (inputId, enabled) => {
    const inp = document.getElementById(inputId);
    if (!inp) return;
    inp.checked = Boolean(enabled);
    inp.closest(".module-toggle-pill")?.classList.toggle("is-off", !enabled);
  };
  syncModPill("ttCourseRemindToggle", state.settings?.enable_course_reminders !== false);
  syncModPill("evtScheduleRemindToggle", state.settings?.enable_schedule_reminders !== false);
  syncModPill("evtDailyRemindToggle", state.settings?.enable_daily_task_reminders !== false);

  // 同步顶部主动陪伴快捷开关与决策模型状态徽章
  const topReminderToggle = document.getElementById("topReminderToggle");
  const topReminderLabel = document.getElementById("topReminderLabel");
  const isRemindOn = Boolean(state.settings?.enable_proactive_reminder || state.proactiveRunning);
  if (topReminderToggle) {
    topReminderToggle.checked = isRemindOn;
    const togglePill = topReminderToggle.closest(".reminder-quick-toggle");
    if (togglePill) {
      togglePill.classList.remove("is-running", "is-on", "is-off");
      togglePill.classList.add(state.proactiveRunning ? "is-running" : isRemindOn ? "is-on" : "is-off");
    }
  }
  if (topReminderLabel) {
    topReminderLabel.textContent = state.proactiveRunning
      ? "陪伴运行中"
      : isRemindOn
      ? "陪伴已启用"
      : "陪伴已关闭";
  }

  const judgeBadge = document.getElementById("topJudgeBadgeBtn");
  if (judgeBadge) {
    const jm = state.jevMode || {};
    judgeBadge.classList.remove("is-ready", "is-warn");
    if (jm.configured) {
      judgeBadge.classList.add("is-ready");
      const shortModel = String(jm.model || jm.protocol || "已就绪").split("/").pop();
      judgeBadge.textContent = `${shortModel}`;
    } else {
      judgeBadge.classList.add("is-warn");
      judgeBadge.textContent = "未配决策模型";
    }
  }

  // 渲染 1~total_weeks 下拉选项
  if (weekSelectEl) {
    weekSelectEl.innerHTML = "";
    for (let w = 1; w <= totalW; w++) {
      const opt = document.createElement("option");
      opt.value = String(w);
      const wParity = w % 2 === 1 ? "单" : "双";
      const isCur = w === cw ? " · 本周" : "";
      opt.textContent = `第 ${w} 周 (${wParity}${isCur})`;
      if (w === state.selectedWeek) {
        opt.selected = true;
      }
      weekSelectEl.appendChild(opt);
    }
  }
}

// ==================== Tab 1：周课表 7列网格渲染 ====================

function renderWeekDatesHeader() {
  const startMonday = parseDateYMD(state.config.start_date);
  const weekOffsetDays = (state.selectedWeek - 1) * 7;
  const todayStr = formatDateYMD(new Date());
  let todayDayIndex = 0;

  for (let day = 1; day <= 7; day++) {
    const cellDate = new Date(startMonday);
    cellDate.setDate(startMonday.getDate() + weekOffsetDays + (day - 1));
    const m = cellDate.getMonth() + 1;
    const d = cellDate.getDate();
    const dateSpan = document.getElementById(`thDate${day}`);
    const thEl = dateSpan ? dateSpan.closest("th") : null;
    if (dateSpan) {
      dateSpan.textContent = `${m}/${d}`;
    }
    const cellYmd = formatDateYMD(cellDate);
    if (cellYmd === todayStr) {
      todayDayIndex = day;
    }
    if (thEl) {
      if (cellYmd === todayStr) {
        thEl.classList.add("today-col");
      } else {
        thEl.classList.remove("today-col");
      }
    }
  }
  return todayDayIndex;
}

function getWeekDateMap(weekNum = state.selectedWeek) {
  const startMonday = parseDateYMD(state.config.start_date);
  const weekOffsetDays = (weekNum - 1) * 7;
  const map = {};
  const reverse = {};
  for (let day = 1; day <= 7; day++) {
    const cellDate = new Date(startMonday);
    cellDate.setDate(startMonday.getDate() + weekOffsetDays + (day - 1));
    const ymd = formatDateYMD(cellDate);
    map[day] = ymd;
    reverse[ymd] = day;
  }
  return { byDay: map, byDate: reverse };
}

function renderScheduleGrid() {
  const todayDayIndex = renderWeekDatesHeader();

  const tbody = document.getElementById("scheduleGridBody");
  tbody.innerHTML = "";

  const periodNums = getSortedPeriodNumbers(state.config.period_times);
  const maxPeriod = periodNums[periodNums.length - 1] || 12;
  const selWeek = state.selectedWeek;
  const { byDay: weekDateByDay, byDate: dayByWeekDate } = getWeekDateMap(selWeek);

  const weekCancelEvents = (Array.isArray(state.events) ? state.events : []).filter(
    (e) => e.type === "cancel_course" && dayByWeekDate[e.date]
  );
  const weekMakeupEvents = (Array.isArray(state.events) ? state.events : []).filter(
    (e) => e.type === "makeup_course" && dayByWeekDate[e.date]
  );

  // 构建 [day][period] 的课程映射与被跨行占用的标记
  const skipMap = {}; // key: `${day}-${period}` -> true
  const slotCoursesMap = {}; // key: `${day}-${period}` -> { span, courses: [] }

  // 仅展示当前选中周生效的固定课程，并叠加当周停课/调课状态
  const fixedCourses = state.courses
    .filter((c) => Array.isArray(c.weeks) && c.weeks.map(Number).includes(selWeek))
    .map((c) => {
      const dayDate = weekDateByDay[c.day_of_week] || "";
      const cancelEvt = weekCancelEvents.find(
        (ev) =>
          ev.date === dayDate &&
          (ev.target_course_id
            ? ev.target_course_id === c.id
            : String(ev.title || "").trim().toLowerCase() === String(c.name || "").trim().toLowerCase())
      );
      return cancelEvt ? { ...c, _cancelEvt: cancelEvt } : c;
    });

  const makeupCourses = weekMakeupEvents.map((ev) => {
    const day = dayByWeekDate[ev.date] || 1;
    const sp = Math.max(1, Number(ev.start_period) || 1);
    const ep = Math.min(maxPeriod, Math.max(sp, Number(ev.end_period) || sp));
    const cancelEvt = weekCancelEvents.find((ce) => ce.date === ev.date && ce.target_course_id === ev.id) || null;
    return {
      id: ev.id,
      name: ev.title,
      teacher: ev.teacher || "",
      location: ev.location || "",
      day_of_week: day,
      start_period: sp,
      end_period: ep,
      weeks: [selWeek],
      color: ev.color || "#10B981",
      remind: ev.remind !== false,
      advance_min: ev.advance_min !== undefined && ev.advance_min !== null ? Number(ev.advance_min) : 30,
      _isMakeup: true,
      _makeupEvt: ev,
      _cancelEvt: cancelEvt,
    };
  });

  const relevantCourses = [...fixedCourses, ...makeupCourses];

  relevantCourses.sort((a, b) => {
    const pDiff = (a.start_period || 1) - (b.start_period || 1);
    if (pDiff !== 0) return pDiff;
    if (Boolean(a._isMakeup) !== Boolean(b._isMakeup)) return a._isMakeup ? -1 : 1;
    return 0;
  });

  for (const course of relevantCourses) {
    const day = Math.min(7, Math.max(1, Number(course.day_of_week) || 1));
    const sp = Math.max(1, Number(course.start_period) || 1);
    const ep = Math.min(maxPeriod, Math.max(sp, Number(course.end_period) || sp));

    // 检查该区间是否已被之前的卡片跨行覆盖
    let conflictWithSpan = false;
    for (let p = sp; p <= ep; p++) {
      if (skipMap[`${day}-${p}`]) {
        conflictWithSpan = true;
        break;
      }
    }

    const slotKey = `${day}-${sp}`;
    if (!slotCoursesMap[slotKey]) {
      if (!conflictWithSpan) {
        const span = ep - sp + 1;
        slotCoursesMap[slotKey] = { span, courses: [course] };
        for (let p = sp + 1; p <= ep; p++) {
          skipMap[`${day}-${p}`] = true;
        }
      } else {
        // 如果部分节次冲突，降级为单节显示
        if (!skipMap[slotKey]) {
          slotCoursesMap[slotKey] = { span: 1, courses: [course] };
        }
      }
    } else {
      // 同一大节起始位置有多门课程（如单双周同位置不同课或调入补课与停课同槽位）
      slotCoursesMap[slotKey].courses.push(course);
    }
  }

  for (const pNum of periodNums) {
    const tr = document.createElement("tr");

    // 左侧节次时间列
    const pInfo = (state.config.period_times && state.config.period_times[String(pNum)]) || {
      start: "08:00",
      end: "08:45",
    };
    const tdPeriod = document.createElement("td");
    tdPeriod.className = "period-cell";
    tdPeriod.innerHTML = `
      <div class="period-num">第 ${pNum} 节</div>
      <div class="period-time">${pInfo.start} - ${pInfo.end}</div>
    `;
    tr.appendChild(tdPeriod);

    // 周一至周日 7 列
    for (let day = 1; day <= 7; day++) {
      const key = `${day}-${pNum}`;
      if (skipMap[key]) {
        continue;
      }

      const td = document.createElement("td");
      td.className = day === todayDayIndex ? "grid-slot-cell is-today-col" : "grid-slot-cell";
      const slotData = slotCoursesMap[key];

      if (slotData && slotData.courses.length > 0) {
        if (slotData.span > 1) {
          td.rowSpan = slotData.span;
          td.style.height = `${slotData.span * 66}px`;
        }

        const totalInSlot = slotData.courses.length;
        const stack = document.createElement("div");
        stack.className =
          totalInSlot > 1 ? "slot-cards-stack multi-course-drawer" : "slot-cards-stack";

        // 确定哪一门课作为主卡展开（优先用户手动切换选中的课，否则优先正常课/调入课）
        const savedFocusId = state.slotFocusedCourseId[key];
        let focusedIdx = 0;
        if (savedFocusId) {
          const foundIdx = slotData.courses.findIndex((c) => c.id === savedFocusId);
          if (foundIdx !== -1) focusedIdx = foundIdx;
        } else {
          const nonCancelledIdx = slotData.courses.findIndex((c) => !c._cancelEvt);
          if (nonCancelledIdx !== -1) focusedIdx = nonCancelledIdx;
        }

        slotData.courses.forEach((course, idx) => {
          const isActive =
            Array.isArray(course.weeks) && course.weeks.map(Number).includes(selWeek);
          const isPrimary = totalInSlot === 1 || idx === focusedIdx;
          const weeksText = formatWeeksSummary(course.weeks);
          const cancelEvt = course._cancelEvt || null;
          const makeupEvt = course._makeupEvt || null;
          const isCancelledSlot = Boolean(cancelEvt);
          const isMakeupSlot = Boolean(course._isMakeup && makeupEvt);

          // 规避旧数据中 teacher 与 location 错位或重复显示的问题
          const { cleanLoc, cleanTeacher } = normalizeLocationAndTeacher(
            course.location,
            course.teacher
          );

          const card = document.createElement("div");
          const courseColor = course.color || "#5B5BD6";
          card.style.setProperty("--course-accent", courseColor);
          card.style.setProperty("--course-rgb", hexToRgbTriplet(courseColor));

          if (isPrimary) {
            card.className = `course-card primary-card ${
              isActive ? "active-week" : "inactive-week"
            }${isCancelledSlot ? " is-cancelled-slot" : ""}${isMakeupSlot ? " is-makeup-course" : ""}`;
            const teacherHtml = cleanTeacher ? `<span>👤 ${escapeHtml(cleanTeacher)}</span>` : "";
            const locHtml = cleanLoc ? `<span>📍 ${escapeHtml(cleanLoc)}</span>` : "";
            let badgeLabel = isActive ? weeksText : `[非本周] ${weeksText}`;
            const cancelGroupId = (cancelEvt && cancelEvt.reschedule_group_id) || "";
            const isRescheduledCancel = Boolean(
              isCancelledSlot &&
                cancelGroupId &&
                (cancelEvt.target_date ||
                  (state.events || []).some(
                    (ev) => ev.type === "makeup_course" && ev.reschedule_group_id === cancelGroupId
                  ))
            );
            if (isCancelledSlot) {
              const tdStr = String(cancelEvt.target_date || "").trim();
              const cNote = String(cancelEvt.note || "").trim();
              badgeLabel = tdStr
                ? `↪️ 已调至 ${tdStr.slice(5)}`
                : cNote.includes("请假")
                ? "🚫 已请假"
                : cNote.includes("假")
                ? `🏖️ ${cNote.slice(0, 8)}`
                : "🚫 已停课";
            } else if (isMakeupSlot) {
              const odStr = String(makeupEvt.origin_date || "").trim();
              badgeLabel = odStr ? `🔄 由 ${odStr.slice(5)} 调入` : "🔄 调课";
            }
            const switchPillHtml =
              totalInSlot > 1
                ? `<span class="drawer-switch-hint" title="点击切换到同一时间段的另一门课">⇄ ${
                    idx + 1
                  }/${totalInSlot}</span>`
                : "";

            const advMin = course.advance_min !== undefined && course.advance_min !== null ? Number(course.advance_min) : 30;
            const advLabel = advMin === 0 ? "准点 (0分钟)" : `提前 ${advMin} 分钟`;
            const remindCornerHtml = isCancelledSlot
              ? `<span class="course-remind-corner" title="该节次已停课/请假">🚫</span>`
              : course.remind === false
              ? `<span class="course-remind-corner" title="此课程闹钟已关闭（AI 仍知晓）">🔕</span>`
              : `<span class="course-remind-corner" title="${advLabel}提醒">🔔</span>`;

            const undoGroupId =
              (isMakeupSlot && makeupEvt.reschedule_group_id) || (isRescheduledCancel ? cancelGroupId : "");
            const undoBtnHtml = undoGroupId
              ? `<button type="button" class="course-undo-pill" title="一键撤销本次调课并恢复原课表">↩️ 撤销</button>`
              : isCancelledSlot && cancelEvt?.id
              ? `<button type="button" class="course-undo-pill" title="恢复本周这节课正常上课">↩️ 恢复</button>`
              : "";

            card.innerHTML = `
              <div>
                <div class="course-card-head">
                  <div class="course-card-title">${escapeHtml(course.name)}</div>
                  <div class="course-card-icons">
                    ${remindCornerHtml}
                    ${switchPillHtml}
                  </div>
                </div>
                <div class="course-card-meta">
                  ${locHtml}
                  ${teacherHtml}
                </div>
              </div>
              <div class="course-card-foot">
                <span class="course-card-badge">${escapeHtml(badgeLabel)}</span>
                ${undoBtnHtml}
              </div>
            `;

            if (totalInSlot > 1) {
              const switchBtn = card.querySelector(".drawer-switch-hint");
              if (switchBtn) {
                switchBtn.addEventListener("click", (e) => {
                  e.stopPropagation();
                  const nextCourse = slotData.courses[(idx + 1) % totalInSlot];
                  state.slotFocusedCourseId[key] = nextCourse.id;
                  renderScheduleGrid();
                });
              }
            }

            const undoBtn = card.querySelector(".course-undo-pill");
            if (undoBtn && undoGroupId) {
              undoBtn.addEventListener("click", (e) => {
                e.stopPropagation();
                handleUndoReschedule(undoGroupId, course.name);
              });
            } else if (undoBtn && isCancelledSlot && cancelEvt?.id) {
              undoBtn.addEventListener("click", (e) => {
                e.stopPropagation();
                handleRestoreCancelledCourse(cancelEvt.id, course.name);
              });
            }

            card.addEventListener("click", (e) => {
              e.stopPropagation();
              if (isMakeupSlot) {
                openEditRescheduleModal(makeupEvt);
                return;
              }
              openCourseModal(course);
            });
          } else {
            // 底部折叠抽屉窄条：悬停或点击第 1 下即可展开为主卡，展开后再点可编辑
            card.className = `course-card drawer-strip ${
              isActive ? "active-week" : "inactive-week"
            }`;
            card.title = `点击展开查看《${course.name}》(${weeksText})`;
            card.innerHTML = `
              <span class="drawer-strip-title">▸ ${escapeHtml(course.name)}</span>
              <span class="drawer-strip-week">${escapeHtml(weeksText)}</span>
            `;

            card.addEventListener("click", (e) => {
              e.stopPropagation();
              state.slotFocusedCourseId[key] = course.id;
              renderScheduleGrid();
            });
          }

          stack.appendChild(card);
        });

        td.appendChild(stack);
      } else {
        td.classList.add("empty-slot");
        td.title = `点击添加 ${WEEKDAY_NAMES[day]} 第${pNum}节 课程`;
        td.addEventListener("click", () => {
          const defaultEnd = Math.min(maxPeriod, pNum + 1);
          openCourseModal(null, {
            day_of_week: day,
            start_period: pNum,
            end_period: defaultEnd,
          });
        });
      }

      tr.appendChild(td);
    }

    tbody.appendChild(tr);
  }
}

function normalizeLocationAndTeacher(rawLoc, rawTeacher) {
  let cleanLoc = String(rawLoc || "").trim();
  let cleanTeacher = String(rawTeacher || "").trim();

  // 如果 location 是 "天工南212 王新蕾"，而 teacher 为空或误存成了 "天工南212"
  if (cleanLoc && /\s+/.test(cleanLoc)) {
    const parts = cleanLoc.split(/\s+/).filter(Boolean);
    if (parts.length === 2) {
      const [p0, p1] = parts;
      const p0IsRoom = /(\d|楼|室|馆|区|场|教|院|堂|实验室|中心)/.test(p0);
      const p1IsRoom = /(\d|楼|室|馆|区|场|教|院|堂|实验室|中心)/.test(p1);
      if (p0IsRoom && !p1IsRoom) {
        if (!cleanTeacher || cleanTeacher === p0 || cleanTeacher === cleanLoc) {
          return { cleanLoc: p0, cleanTeacher: p1 };
        }
      } else if (p1IsRoom && !p0IsRoom) {
        if (!cleanTeacher || cleanTeacher === p1 || cleanTeacher === cleanLoc) {
          return { cleanLoc: p1, cleanTeacher: p0 };
        }
      } else if (!cleanTeacher || cleanTeacher === p0) {
        return { cleanLoc: p0, cleanTeacher: p1 };
      }
    }
  }

  // 如果 teacher 和 location 完全颠倒（例如 teacher="天工南212" 含数字/楼宇，而 location="王新蕾" 不含数字）
  if (cleanLoc && cleanTeacher) {
    if (cleanTeacher === cleanLoc) {
      return { cleanLoc, cleanTeacher: "" };
    }
    const locLooksLikeRoom = /(\d|楼|室|馆|区|场|实验室|中心)/.test(cleanLoc);
    const teacherLooksLikeRoom = /(\d|楼|室|馆|区|场|实验室|中心)/.test(cleanTeacher);
    if (teacherLooksLikeRoom && !locLooksLikeRoom && cleanLoc.length <= 6) {
      return { cleanLoc: cleanTeacher, cleanTeacher: cleanLoc };
    }
  }

  return { cleanLoc, cleanTeacher };
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// ==================== 课程新增/编辑弹窗 ====================

function renderColorPresets(selectedColor) {
  const container = document.getElementById("colorPresets");
  const colorInput = document.getElementById("courseColorInput");
  container.innerHTML = "";
  for (const hex of PALETTE) {
    const swatch = document.createElement("button");
    swatch.type = "button";
    swatch.className = `color-swatch ${
      hex.toLowerCase() === String(selectedColor).toLowerCase() ? "active" : ""
    }`;
    swatch.style.backgroundColor = hex;
    swatch.addEventListener("click", () => {
      colorInput.value = hex;
      container.querySelectorAll(".color-swatch").forEach((el) => el.classList.remove("active"));
      swatch.classList.add("active");
    });
    container.appendChild(swatch);
  }
}

function populatePeriodSelects(startVal = 1, endVal = 2) {
  const startSel = document.getElementById("courseStartPeriodSelect");
  const endSel = document.getElementById("courseEndPeriodSelect");
  const periodNums = getSortedPeriodNumbers(state.config.period_times);

  startSel.innerHTML = "";
  endSel.innerHTML = "";

  for (const p of periodNums) {
    const opt1 = document.createElement("option");
    opt1.value = String(p);
    opt1.textContent = `第 ${p} 节`;
    if (p === Number(startVal)) opt1.selected = true;
    startSel.appendChild(opt1);

    const opt2 = document.createElement("option");
    opt2.value = String(p);
    opt2.textContent = `第 ${p} 节`;
    if (p === Number(endVal)) opt2.selected = true;
    endSel.appendChild(opt2);
  }
}

function renderWeekPills(selectedWeeks = []) {
  const container = document.getElementById("weekPillsContainer");
  container.innerHTML = "";
  const totalW = Math.max(1, Number(state.config.total_weeks) || 20);
  const selectedSet = new Set(selectedWeeks.map(Number));

  for (let w = 1; w <= totalW; w++) {
    const pill = document.createElement("div");
    pill.className = `week-pill ${selectedSet.has(w) ? "selected" : ""}`;
    pill.dataset.week = String(w);
    pill.textContent = `${w}周`;
    pill.addEventListener("click", () => {
      pill.classList.toggle("selected");
    });
    container.appendChild(pill);
  }
}

function getSelectedWeekPills() {
  const pills = document.querySelectorAll("#weekPillsContainer .week-pill.selected");
  return Array.from(pills)
    .map((el) => parseInt(el.dataset.week, 10))
    .filter((n) => !isNaN(n))
    .sort((a, b) => a - b);
}

function openCourseModal(course = null, prefill = {}) {
  const modal = document.getElementById("courseModal");
  const titleEl = document.getElementById("courseModalTitle");
  const deleteBtn = document.getElementById("deleteCourseBtn");
  const rescheduleBtn = document.getElementById("openRescheduleFromCourseBtn");
  const singleBar = document.getElementById("courseSingleActionsBar");
  const noticeEl = document.getElementById("courseRescheduleNotice");

  const totalW = Math.max(1, Number(state.config.total_weeks) || 20);
  const allWeeks = Array.from({ length: totalW }, (_, i) => i + 1);

  if (course) {
    titleEl.textContent = "编辑固定课程";
    const { cleanLoc, cleanTeacher } = normalizeLocationAndTeacher(
      course.location,
      course.teacher
    );
    document.getElementById("courseIdInput").value = course.id || "";
    document.getElementById("courseNameInput").value = course.name || "";
    document.getElementById("courseTeacherInput").value = cleanTeacher;
    document.getElementById("courseLocationInput").value = cleanLoc;
    document.getElementById("courseDaySelect").value = String(course.day_of_week || 1);
    const color = course.color || PALETTE[0];
    document.getElementById("courseColorInput").value = color;
    renderColorPresets(color);
    populatePeriodSelects(course.start_period || 1, course.end_period || course.start_period || 2);
    document.getElementById("courseRemindInput").checked = course.remind !== false;
    document.getElementById("courseAdvanceSelect").value = String(
      course.advance_min !== undefined && course.advance_min !== null ? course.advance_min : 30
    );
    renderWeekPills(Array.isArray(course.weeks) ? course.weeks : allWeeks);
    if (singleBar) singleBar.style.display = "flex";
    deleteBtn.style.display = "inline-flex";

    const cancelEvt = course._cancelEvt || null;
    const rsGroupId = cancelEvt?.reschedule_group_id || "";
    const isRescheduledCancel = Boolean(
      cancelEvt &&
        rsGroupId &&
        (cancelEvt.target_date ||
          (state.events || []).some(
            (ev) => ev.type === "makeup_course" && ev.reschedule_group_id === rsGroupId
          ))
    );
    const cancelSingleBtn = document.getElementById("cancelSingleCourseBtn");
    if (noticeEl) {
      if (isRescheduledCancel) {
        noticeEl.textContent = `ℹ️ 本周该节次已临时调至 ${cancelEvt.target_date || "其他日期"}，下方表单修改将影响整学期固定课表。`;
        noticeEl.style.display = "block";
      } else if (cancelEvt) {
        noticeEl.textContent = `ℹ️ 本周该节次已标记停课/请假（${cancelEvt.note || "停课"}），下方表单修改将影响整学期固定课表。`;
        noticeEl.style.display = "block";
      } else {
        noticeEl.style.display = "none";
      }
    }

    if (cancelSingleBtn) {
      if (cancelEvt) {
        cancelSingleBtn.textContent = "↩️ 恢复本周上课";
        cancelSingleBtn.style.display = "inline-flex";
        cancelSingleBtn.onclick = async () => {
          closeModal("courseModal");
          await handleRestoreCancelledCourse(cancelEvt.id, course.name);
        };
      } else {
        cancelSingleBtn.textContent = "🚫 仅本日请假/停课";
        cancelSingleBtn.style.display = "inline-flex";
        cancelSingleBtn.onclick = async () => {
          const { byDay } = getWeekDateMap(state.selectedWeek);
          const targetDate = byDay[course.day_of_week] || formatDateYMD(new Date());
          closeModal("courseModal");
          await handleCancelSingleCourse(course.id, course.name, targetDate, "请假");
        };
      }
    }

    if (rescheduleBtn) {
      if (isRescheduledCancel) {
        rescheduleBtn.textContent = "🔄 修改本次调课";
        rescheduleBtn.style.display = "inline-flex";
        rescheduleBtn.onclick = () => {
          const mkEvt = (state.events || []).find(
            (ev) =>
              ev.type === "makeup_course" &&
              ev.reschedule_group_id === rsGroupId &&
              (!ev.target_course_id || ev.target_course_id === course.id)
          );
          closeModal("courseModal");
          if (mkEvt) {
            openEditRescheduleModal(mkEvt);
          } else {
            showToast("未找到对应的调入补课记录", "warning");
          }
        };
      } else if (cancelEvt) {
        rescheduleBtn.style.display = "none";
        rescheduleBtn.onclick = null;
      } else {
        rescheduleBtn.textContent = "🔄 临时调课";
        rescheduleBtn.style.display = "inline-flex";
        rescheduleBtn.onclick = () => {
          closeModal("courseModal");
          openRescheduleCourseModal(course);
        };
      }
    }
  } else {
    if (singleBar) singleBar.style.display = "none";
    const cancelSingleBtn = document.getElementById("cancelSingleCourseBtn");
    if (cancelSingleBtn) {
      cancelSingleBtn.style.display = "none";
      cancelSingleBtn.onclick = null;
    }
    titleEl.textContent = prefill.name ? `为《${prefill.name}》增加上课时段` : "添加固定课程";
    if (noticeEl) noticeEl.style.display = "none";
    document.getElementById("courseIdInput").value = "";
    document.getElementById("courseNameInput").value = prefill.name || "";
    document.getElementById("courseTeacherInput").value = prefill.teacher || "";
    document.getElementById("courseLocationInput").value = prefill.location || "";
    document.getElementById("courseDaySelect").value = String(prefill.day_of_week || 1);
    const randomColor = prefill.color || PALETTE[state.courses.length % PALETTE.length];
    document.getElementById("courseColorInput").value = randomColor;
    renderColorPresets(randomColor);
    populatePeriodSelects(prefill.start_period || 1, prefill.end_period || 2);
    document.getElementById("courseRemindInput").checked = true;
    document.getElementById("courseAdvanceSelect").value = String(state.settings?.default_course_advance_min ?? 30);
    renderWeekPills(allWeeks);
    deleteBtn.style.display = "none";
    if (rescheduleBtn) {
      rescheduleBtn.style.display = "none";
      rescheduleBtn.onclick = null;
    }
  }

  modal.style.display = "flex";
}

function populateReschedulePeriodSelects(startVal = 1, endVal = 2) {
  const startSel = document.getElementById("rsStartPeriod");
  const endSel = document.getElementById("rsEndPeriod");
  if (!startSel || !endSel) return;
  const periodNums = getSortedPeriodNumbers(state.config.period_times);
  startSel.innerHTML = "";
  endSel.innerHTML = "";
  for (const p of periodNums) {
    const pInfo = (state.config.period_times && state.config.period_times[String(p)]) || {};
    const label = pInfo.start ? `第 ${p} 节 (${pInfo.start})` : `第 ${p} 节`;
    const opt1 = document.createElement("option");
    opt1.value = String(p);
    opt1.textContent = label;
    if (p === Number(startVal)) opt1.selected = true;
    startSel.appendChild(opt1);

    const opt2 = document.createElement("option");
    opt2.value = String(p);
    opt2.textContent = label;
    if (p === Number(endVal)) opt2.selected = true;
    endSel.appendChild(opt2);
  }
}

function refreshRescheduleConflictBanner() {
  const banner = document.getElementById("rsConflictBanner");
  if (!banner) return;
  const toDateStr = document.getElementById("rsToDate")?.value || "";
  const sp = parseInt(document.getElementById("rsStartPeriod")?.value, 10) || 1;
  const ep = Math.max(sp, parseInt(document.getElementById("rsEndPeriod")?.value, 10) || sp);
  const excludeEvtId = document.getElementById("rsEventId")?.value.trim() || "";
  if (!toDateStr) {
    banner.style.display = "none";
    return;
  }
  const startMonday = parseDateYMD(state.config.start_date);
  const targetD = parseDateYMD(toDateStr);
  const diffDays = Math.round((targetD - startMonday) / 86400000);
  const weekNum = Math.floor(diffDays / 7) + 1;
  const jsDay = targetD.getDay();
  const isoDay = jsDay === 0 ? 7 : jsDay;

  const events = Array.isArray(state.events) ? state.events : [];
  const dayCancels = events.filter((e) => e.type === "cancel_course" && e.date === toDateStr);
  const conflicts = [];

  if (weekNum >= 1 && weekNum <= (Number(state.config.total_weeks) || 20)) {
    for (const c of state.courses || []) {
      if (Number(c.day_of_week) !== isoDay) continue;
      if (!Array.isArray(c.weeks) || !c.weeks.map(Number).includes(weekNum)) continue;
      const isCancelled = dayCancels.some((ce) =>
        ce.target_course_id
          ? ce.target_course_id === c.id
          : String(ce.title || "").trim().toLowerCase() === String(c.name || "").trim().toLowerCase()
      );
      if (isCancelled) continue;
      const csp = Math.max(1, Number(c.start_period) || 1);
      const cep = Math.max(csp, Number(c.end_period) || csp);
      if (!(ep < csp || sp > cep)) {
        conflicts.push(`《${c.name}》(第${csp}-${cep}节)`);
      }
    }
  }

  for (const ev of events) {
    if (ev.type !== "makeup_course" || ev.date !== toDateStr) continue;
    if (excludeEvtId && ev.id === excludeEvtId) continue;
    const esp = Math.max(1, Number(ev.start_period) || 1);
    const eep = Math.max(esp, Number(ev.end_period) || esp);
    if (!(ep < esp || sp > eep)) {
      conflicts.push(`《${ev.title}》(调入 第${esp}-${eep}节)`);
    }
  }

  if (conflicts.length) {
    banner.textContent = `⚠️ 节次冲突提示：${toDateStr} 第${sp}-${ep}节与 ${conflicts.join("、")} 时间重叠（仍可提交保存）。`;
    banner.style.display = "block";
  } else {
    banner.style.display = "none";
  }
}

function openRescheduleCourseModal(course) {
  if (!course) return;
  const modal = document.getElementById("rescheduleCourseModal");
  if (!modal) return;
  const { byDay } = getWeekDateMap(state.selectedWeek);
  const fromDate = byDay[course.day_of_week] || formatDateYMD(new Date());
  const nextD = parseDateYMD(fromDate);
  nextD.setDate(nextD.getDate() + 1);
  const defaultToDate = formatDateYMD(nextD);
  const sp = Math.max(1, Number(course.start_period) || 1);
  const ep = Math.max(sp, Number(course.end_period) || sp);
  const wdName = WEEKDAY_NAMES[course.day_of_week] || "";
  state.rsPeriodSpan = ep - sp;

  document.getElementById("rsMode").value = "create";
  document.getElementById("rsEventId").value = "";
  document.getElementById("rsGroupId").value = "";
  document.getElementById("rsModalTitle").textContent = "🔄 临时调课（不改原课表模板）";
  document.getElementById("rsSubmitBtn").textContent = "🔄 确认临时调课";
  document.getElementById("rsCourseId").value = course.id || "";
  document.getElementById("rsCourseTitleDisplay").textContent = `${course.name}（第${state.selectedWeek}周 ${wdName} 第${sp}-${ep}节）`;
  const fromInp = document.getElementById("rsFromDate");
  fromInp.value = fromDate;
  fromInp.disabled = false;
  document.getElementById("rsToDate").value = defaultToDate;
  populateReschedulePeriodSelects(sp, ep);
  document.getElementById("rsLocation").value = course.location || "";
  document.getElementById("rsNote").value = "";
  document.getElementById("rsRemindRow").style.display = "none";
  document.getElementById("rsUndoBtn").style.display = "none";
  document.getElementById("rsUndoBtn").onclick = null;
  document.getElementById("rsEditOriginCourseBtn").style.display = "none";
  document.getElementById("rsEditOriginCourseBtn").onclick = null;
  refreshRescheduleConflictBanner();
  modal.style.display = "flex";
}

function openEditRescheduleModal(makeupEvt) {
  if (!makeupEvt) return;
  const modal = document.getElementById("rescheduleCourseModal");
  if (!modal) return;
  const sp = Math.max(1, Number(makeupEvt.start_period) || 1);
  const ep = Math.max(sp, Number(makeupEvt.end_period) || sp);
  state.rsPeriodSpan = ep - sp;

  document.getElementById("rsMode").value = "edit";
  document.getElementById("rsEventId").value = makeupEvt.id || "";
  document.getElementById("rsGroupId").value = makeupEvt.reschedule_group_id || "";
  document.getElementById("rsModalTitle").textContent = "🔄 编辑本次调课（仅影响本次）";
  document.getElementById("rsSubmitBtn").textContent = "💾 保存本次调课";
  document.getElementById("rsCourseId").value = makeupEvt.target_course_id || "";
  const originLabel = makeupEvt.origin_date || "原课表";
  document.getElementById("rsCourseTitleDisplay").textContent =
    `${makeupEvt.title}（原 ${originLabel} → 当前调至 ${makeupEvt.date} 第${sp}-${ep}节）`;

  const fromInp = document.getElementById("rsFromDate");
  fromInp.value = makeupEvt.origin_date || makeupEvt.date || "";
  fromInp.disabled = true;
  document.getElementById("rsToDate").value = makeupEvt.date || "";
  populateReschedulePeriodSelects(sp, ep);
  document.getElementById("rsLocation").value = makeupEvt.location || "";
  document.getElementById("rsNote").value = makeupEvt.note || "";

  document.getElementById("rsRemindRow").style.display = "grid";
  document.getElementById("rsRemindInput").checked = makeupEvt.remind !== false;
  document.getElementById("rsAdvanceInput").value = String(
    makeupEvt.advance_min !== undefined && makeupEvt.advance_min !== null ? makeupEvt.advance_min : 30
  );

  const undoBtn = document.getElementById("rsUndoBtn");
  undoBtn.style.display = "inline-flex";
  undoBtn.onclick = async () => {
    closeModal("rescheduleCourseModal");
    await handleUndoReschedule(makeupEvt.reschedule_group_id || makeupEvt.id, makeupEvt.title);
  };

  const origCourse = state.courses.find((c) => c.id === makeupEvt.target_course_id);
  const editOrigBtn = document.getElementById("rsEditOriginCourseBtn");
  if (origCourse) {
    editOrigBtn.style.display = "inline-flex";
    editOrigBtn.onclick = () => {
      closeModal("rescheduleCourseModal");
      openCourseModal(origCourse);
    };
  } else {
    editOrigBtn.style.display = "none";
    editOrigBtn.onclick = null;
  }
  refreshRescheduleConflictBanner();
  modal.style.display = "flex";
}

async function handleRescheduleCourseSubmit(e) {
  e.preventDefault();
  const mode = document.getElementById("rsMode")?.value || "create";
  const event_id = document.getElementById("rsEventId")?.value.trim() || "";
  const course_id = document.getElementById("rsCourseId").value.trim();
  const from_date = document.getElementById("rsFromDate").value;
  const to_date = document.getElementById("rsToDate").value;
  const start_period = parseInt(document.getElementById("rsStartPeriod").value, 10) || 1;
  const end_period = parseInt(document.getElementById("rsEndPeriod").value, 10) || start_period;
  const location = document.getElementById("rsLocation").value.trim();
  const note = document.getElementById("rsNote").value.trim();

  if (end_period < start_period) {
    showToast("结束节次不能小于起始节次", "error");
    return;
  }

  try {
    let payload;
    if (mode === "edit") {
      if (!event_id || !to_date) {
        showToast("请选择调课目标日期", "error");
        return;
      }
      const remind = document.getElementById("rsRemindInput")?.checked ?? true;
      const advance_min = parseAdvanceMinutes(
        document.getElementById("rsAdvanceInput")?.value,
        state.settings?.default_course_advance_min ?? 30
      );
      payload = {
        action: "update",
        event_id,
        to_date,
        start_period,
        end_period,
        location,
        note,
        remind,
        advance_min,
        view_date: state.todayDate,
      };
    } else {
      if (!course_id || !from_date || !to_date) {
        showToast("请填写完整的原日期与调课目标日期", "error");
        return;
      }
      payload = {
        action: "single",
        course_id,
        from_date,
        to_date,
        start_period,
        end_period,
        location,
        note,
        view_date: state.todayDate,
      };
    }

    const res = await callBridgeApi("course/reschedule", "POST", payload);
    const data = res?.data || res;
    if (Array.isArray(data?.events)) state.events = data.events;
    if (data?.today_overview && state.todayDate === formatDateYMD(new Date())) state.dayOverview = data.today_overview;
    if (data?.day_overview) state.dayOverview = data.day_overview;
    closeModal("rescheduleCourseModal");
    renderScheduleGrid();
    renderEventsList();
    renderTodayView();
    showToast(data?.message || (mode === "edit" ? "已更新本次调课" : "已完成临时调课"), "success");
  } catch (err) {
    showToast(`调课失败: ${err.message || err}`, "error");
  }
}

function openMoveDayCoursesModal() {
  const modal = document.getElementById("moveDayCoursesModal");
  if (!modal) return;
  const todayStr = formatDateYMD(new Date());
  const fromInp = document.getElementById("mdFromDate");
  const toInp = document.getElementById("mdToDate");
  if (fromInp && !fromInp.value) fromInp.value = todayStr;
  if (toInp && !toInp.value) {
    const nextD = new Date();
    nextD.setDate(nextD.getDate() + 1);
    toInp.value = formatDateYMD(nextD);
  }
  document.getElementById("mdNote").value = "";
  modal.style.display = "flex";
  refreshMoveDayPreview();
}

async function refreshMoveDayPreview() {
  const box = document.getElementById("moveDayPreviewBox");
  const from_date = document.getElementById("mdFromDate")?.value;
  const to_date = document.getElementById("mdToDate")?.value;
  const mode = document.getElementById("mdMode")?.value || "move";
  if (!box) return;
  if (!from_date || !to_date) {
    box.textContent = "请选择源日期和目标日期以预览受影响课程...";
    return;
  }
  if (from_date === to_date) {
    box.textContent = "⚠️ 源日期与目标日期不能相同";
    return;
  }
  box.textContent = "正在预览受影响课程...";
  try {
    const res = await callBridgeApi("course/reschedule", "POST", {
      action: "day",
      from_date,
      to_date,
      mode,
      dry_run: true,
    });
    const pv = res?.data?.preview || res?.preview;
    if (!pv) return;
    const fmtList = (arr) =>
      arr && arr.length
        ? arr.map((c) => `• 第${c.start_period}-${c.end_period}节 ${c.name} (${c.start_time}-${c.end_time})`).join("<br/>")
        : "（当天无固定课程）";
    const conflictsHtml =
      Array.isArray(pv.conflicts) && pv.conflicts.length
        ? `<div style="margin-top:6px; color:#b45309;">⚠️ <strong>时间重叠提示</strong>：${pv.conflicts
            .map((cf) => `《${escapeHtml(cf.from_name)}》(${escapeHtml(cf.from_period)}) ↔ 《${escapeHtml(cf.to_name)}》(${escapeHtml(cf.to_period)})`)
            .join("；")}</div>`
        : "";
    box.innerHTML =
      `<div><strong>${escapeHtml(pv.summary || "")}</strong></div>` +
      `${conflictsHtml}` +
      `<div style="margin-top:6px;">📤 <strong>${escapeHtml(pv.from_date)}</strong> 课程：<br/>${fmtList(pv.from_courses)}</div>` +
      `<div style="margin-top:6px;">📥 <strong>${escapeHtml(pv.to_date)}</strong> 原有课程：<br/>${fmtList(pv.to_courses)}</div>`;
  } catch (err) {
    box.textContent = `预览失败: ${err.message || err}`;
  }
}

async function handleMoveDayCoursesSubmit(e) {
  e.preventDefault();
  const from_date = document.getElementById("mdFromDate").value;
  const to_date = document.getElementById("mdToDate").value;
  const mode = document.getElementById("mdMode").value || "move";
  const note = document.getElementById("mdNote").value.trim();
  if (!from_date || !to_date) {
    showToast("请填写源日期与目标日期", "error");
    return;
  }
  try {
    const res = await callBridgeApi("course/reschedule", "POST", {
      action: "day",
      from_date,
      to_date,
      mode,
      note,
      dry_run: false,
      view_date: state.todayDate,
    });
    const data = res?.data || res;
    if (Array.isArray(data?.events)) state.events = data.events;
    if (data?.today_overview && state.todayDate === formatDateYMD(new Date())) state.dayOverview = data.today_overview;
    if (data?.day_overview) state.dayOverview = data.day_overview;
    closeModal("moveDayCoursesModal");
    renderScheduleGrid();
    renderEventsList();
    renderTodayView();
    showToast(data?.message || "整天调课完成", "success");
  } catch (err) {
    showToast(`整天调课失败: ${err.message || err}`, "error");
  }
}

async function handleUndoReschedule(groupIdOrEventId, label = "") {
  try {
    const res = await callBridgeApi("course/reschedule", "POST", {
      action: "undo",
      group_id: groupIdOrEventId,
      view_date: state.todayDate,
    });
    const data = res?.data || res;
    if (Array.isArray(data?.events)) state.events = data.events;
    if (Array.isArray(data?.trash)) state.trash = data.trash;
    if (data?.today_overview && state.todayDate === formatDateYMD(new Date())) state.dayOverview = data.today_overview;
    if (data?.day_overview) state.dayOverview = data.day_overview;
    renderScheduleGrid();
    renderEventsList();
    renderTodayView();
    renderTrashList();
    showToast(data?.message || `已撤销《${label}》调课`, "success");
  } catch (err) {
    showToast(`撤销调课失败: ${err.message || err}`, "error");
  }
}

async function handleCancelSingleCourse(courseId, courseName, targetDate, note = "请假") {
  try {
    const res = await callBridgeApi("course/reschedule", "POST", {
      action: "cancel_single",
      course_id: courseId,
      course_name: courseName,
      date: targetDate || state.todayDate,
      note: note || "请假",
      view_date: state.todayDate,
    });
    const data = res?.data || res;
    if (Array.isArray(data?.events)) state.events = data.events;
    if (data?.today_overview && state.todayDate === formatDateYMD(new Date())) state.dayOverview = data.today_overview;
    if (data?.day_overview) state.dayOverview = data.day_overview;
    renderScheduleGrid();
    renderEventsList();
    renderTodayView();
    showToast(data?.message || `已标记《${courseName}》请假停课`, "success");
  } catch (err) {
    showToast(`停课标记失败: ${err.message || err}`, "error");
  }
}

async function handleRestoreCancelledCourse(eventId, label = "") {
  try {
    const res = await callBridgeApi("course/reschedule", "POST", {
      action: "restore_cancel",
      event_id: eventId,
      view_date: state.todayDate,
    });
    const data = res?.data || res;
    if (Array.isArray(data?.events)) state.events = data.events;
    if (Array.isArray(data?.trash)) state.trash = data.trash;
    if (data?.today_overview && state.todayDate === formatDateYMD(new Date())) state.dayOverview = data.today_overview;
    if (data?.day_overview) state.dayOverview = data.day_overview;
    renderScheduleGrid();
    renderEventsList();
    renderTodayView();
    renderTrashList();
    showToast(data?.message || `已恢复《${label}》上课`, "success");
  } catch (err) {
    showToast(`恢复上课失败: ${err.message || err}`, "error");
  }
}

function openCancelDayCoursesModal(defaultFromDate = "") {
  const modal = document.getElementById("cancelDayCoursesModal");
  if (!modal) return;
  const fromInp = document.getElementById("cdFromDate");
  const toInp = document.getElementById("cdToDate");
  const noteInp = document.getElementById("cdNote");
  const effDate = defaultFromDate || state.todayDate || formatDateYMD(new Date());
  if (fromInp) fromInp.value = effDate;
  if (toInp) toInp.value = "";
  if (noteInp && !noteInp.value.trim()) noteInp.value = "放假停课";
  modal.style.display = "flex";
  refreshCancelDayPreview();
}

async function refreshCancelDayPreview() {
  const box = document.getElementById("cancelDayPreviewBox");
  const from_date = document.getElementById("cdFromDate")?.value;
  const to_date = document.getElementById("cdToDate")?.value;
  const note = document.getElementById("cdNote")?.value.trim() || "放假停课";
  if (!box) return;
  if (!from_date) {
    box.textContent = "请选择开始日期以预览受影响课程...";
    return;
  }
  if (to_date && to_date < from_date) {
    box.textContent = "⚠️ 结束日期不能早于开始日期";
    return;
  }
  box.textContent = "正在统计当天/区间课程...";
  try {
    const res = await callBridgeApi("course/reschedule", "POST", {
      action: "cancel_day",
      from_date,
      to_date,
      note,
      dry_run: true,
    });
    const pv = res?.data?.preview || res?.preview;
    if (!pv) return;
    const affected = Array.isArray(pv.affected) ? pv.affected : [];
    const lines = affected.length
      ? affected
          .slice(0, 10)
          .map((a) => `• ${escapeHtml(a.date)} ${escapeHtml(a.start_time || "")}《${escapeHtml(a.title)}》`)
          .join("<br/>") + (affected.length > 10 ? `<br/>... 等共 ${affected.length} 节` : "")
      : "（该日期范围内暂无可停课课程）";
    box.innerHTML = `<div><strong>${escapeHtml(pv.summary || "")}</strong></div><div style="margin-top:6px;">${lines}</div>`;
  } catch (err) {
    box.textContent = `预览失败: ${err.message || err}`;
  }
}

async function handleCancelDayCoursesSubmit(e) {
  e.preventDefault();
  const from_date = document.getElementById("cdFromDate")?.value;
  const to_date = document.getElementById("cdToDate")?.value;
  const note = document.getElementById("cdNote")?.value.trim() || "放假停课";
  if (!from_date) return showToast("请选择开始日期", "error");
  try {
    const res = await callBridgeApi("course/reschedule", "POST", {
      action: "cancel_day",
      from_date,
      to_date,
      note,
      dry_run: false,
      view_date: state.todayDate,
    });
    const data = res?.data || res;
    if (Array.isArray(data?.events)) state.events = data.events;
    if (data?.today_overview && state.todayDate === formatDateYMD(new Date())) state.dayOverview = data.today_overview;
    if (data?.day_overview) state.dayOverview = data.day_overview;
    closeModal("cancelDayCoursesModal");
    renderScheduleGrid();
    renderEventsList();
    renderTodayView();
    showToast(data?.message || "已完成放假停课标记", "success");
  } catch (err) {
    showToast(`放假停课失败: ${err.message || err}`, "error");
  }
}

function openDayCourseMetaModal(item) {
  const modal = document.getElementById("dayCourseMetaModal");
  if (!modal || !item) return;
  document.getElementById("dcmCourseId").value = item.id || "";
  document.getElementById("dcmTitle").textContent = `${item.title || ""}（${state.todayDate}）`;
  document.getElementById("dcmLocation").value = item.day_override_has_location ? item.location || "" : "";
  document.getElementById("dcmNote").value = item.day_override_has_note ? item.note || "" : "";
  modal.style.display = "flex";
}

async function handleDayCourseMetaSubmit(e) {
  e.preventDefault();
  const id = document.getElementById("dcmCourseId")?.value.trim();
  const location = document.getElementById("dcmLocation")?.value.trim() || "";
  const note = document.getElementById("dcmNote")?.value.trim() || "";
  if (!id) return;
  try {
    const res = await callBridgeApi("course/toggle", "POST", {
      id,
      scope: "day",
      date: state.todayDate,
      location,
      note,
    });
    const data = res?.data || res;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    closeModal("dayCourseMetaModal");
    renderTodayView();
    showToast(data.message || "已仅今日更新教室/备注", "success");
  } catch (err) {
    showToast(`修改失败: ${err.message || err}`, "error");
  }
}

async function handleSaveCourse(e) {
  e.preventDefault();
  const id = document.getElementById("courseIdInput").value.trim();
  const name = document.getElementById("courseNameInput").value.trim();
  const teacher = document.getElementById("courseTeacherInput").value.trim();
  const location = document.getElementById("courseLocationInput").value.trim();
  const day_of_week = parseInt(document.getElementById("courseDaySelect").value, 10) || 1;
  const start_period = parseInt(document.getElementById("courseStartPeriodSelect").value, 10) || 1;
  const end_period = parseInt(document.getElementById("courseEndPeriodSelect").value, 10) || start_period;
  const color = document.getElementById("courseColorInput").value || "#4F46E5";
  const remind = document.getElementById("courseRemindInput").checked;
  const advance_min = parseAdvanceMinutes(
    document.getElementById("courseAdvanceSelect").value,
    state.settings?.default_course_advance_min ?? 30
  );
  const weeks = getSelectedWeekPills();

  if (!name) {
    showToast("请输入课程名称", "error");
    return;
  }
  if (end_period < start_period) {
    showToast("结束节次不能小于起始节次", "error");
    return;
  }
  if (weeks.length === 0) {
    showToast("请至少选择一个上课教学周次", "error");
    return;
  }

  const coursePayload = {
    name,
    teacher,
    location,
    day_of_week,
    start_period,
    end_period,
    weeks,
    color,
    remind,
    advance_min,
  };
  if (id) {
    coursePayload.id = id;
  }

  try {
    await callBridgeApi("course/save", "POST", coursePayload);
    showToast(`课程《${name}》已保存`, "success");
    closeModal("courseModal");
    await loadOverview(true);
  } catch (err) {
    showToast(`保存课程失败: ${err.message || err}`, "error");
  }
}

async function handleDeleteCourse() {
  const id = document.getElementById("courseIdInput").value.trim();
  const name = document.getElementById("courseNameInput").value.trim();
  if (!id) return;

  try {
    const res = await callBridgeApi("course/delete", "POST", { id });
    const data = res?.data || res;
    if (Array.isArray(data?.events)) state.events = data.events;
    showToast(`已删除课程《${name}》`, "success");
    closeModal("courseModal");
    await loadOverview(true);
    renderEventsList();
  } catch (err) {
    showToast(`删除课程失败: ${err.message || err}`, "error");
  }
}

let clearConfirmTimer = null;

async function handleClearAllCourses(triggerBtnId = "clearAllCoursesBtn") {
  const btn = document.getElementById(triggerBtnId) || document.getElementById("clearAllCoursesBtn");
  if (!state.courses.length) {
    showToast("当前课表已经是空的", "info");
    return;
  }

  // 采用按钮二次点击确认（兼容受限 iframe 禁用 window.confirm 的情况）
  if (btn && btn.dataset.confirming !== "true") {
    btn.dataset.confirming = "true";
    const origText = btn.textContent;
    btn.textContent = `⚠️ 确认清空 ${state.courses.length} 门课？`;
    if (clearConfirmTimer) clearTimeout(clearConfirmTimer);
    clearConfirmTimer = setTimeout(() => {
      btn.dataset.confirming = "false";
      btn.textContent = origText;
    }, 3500);
    return;
  }

  if (btn) {
    btn.dataset.confirming = "false";
    btn.textContent = "🗑️ 清空当前课表";
  }

  try {
    const res = await callBridgeApi("course/delete", "POST", { clear_all: true });
    const data = res?.data || res;
    if (Array.isArray(data?.events)) state.events = data.events;
    const msg = res?.message || res?.data?.message || "已清空全部固定课程";
    showToast(msg, "success");
    await loadOverview(true);
    renderEventsList();
  } catch (err) {
    showToast(`清空课表失败: ${err.message || err}`, "error");
  }
}

// ==================== 全部固定课程总表（筛选、聚合卡片、弹窗添加/编辑） ====================

function parseWeeksStringJS(expr, maxWeek = 20) {
  const text = String(expr || "").trim();
  if (!text) return Array.from({ length: Math.min(16, maxWeek) }, (_, i) => i + 1);
  const weeksSet = new Set();
  const segments = text.split(/[,，;；、\s]+/);
  for (const seg of segments) {
    if (!seg) continue;
    const isOdd = seg.includes("单");
    const isEven = seg.includes("双");
    const rangeMatch = seg.match(/(\d+)\s*[-~至到]\s*(\d+)/);
    if (rangeMatch) {
      let s = parseInt(rangeMatch[1], 10);
      let e = parseInt(rangeMatch[2], 10);
      if (s > e) [s, e] = [e, s];
      for (let w = Math.max(1, s); w <= Math.min(40, e); w++) {
        if (isOdd && w % 2 === 0) continue;
        if (isEven && w % 2 === 1) continue;
        weeksSet.add(w);
      }
    } else {
      const nums = seg.match(/\d+/g);
      if (nums) {
        nums.forEach((n) => {
          const w = parseInt(n, 10);
          if (w >= 1 && w <= 40) weeksSet.add(w);
        });
      }
    }
  }
  const arr = Array.from(weeksSet).sort((a, b) => a - b);
  return arr.length ? arr : Array.from({ length: Math.min(16, maxWeek) }, (_, i) => i + 1);
}

function renderAllCoursesList() {
  const container = document.getElementById("allCoursesListContainer");
  const counterEl = document.getElementById("coursesCounter");
  const uniqueCourseCount = new Set(state.courses.map((c) => (c.name || "").trim())).size;
  if (counterEl) {
    counterEl.textContent =
      uniqueCourseCount !== state.courses.length
        ? `${uniqueCourseCount}门 / ${state.courses.length}时段`
        : String(state.courses.length);
  }
  if (!container) return;

  const keyword = (document.getElementById("courseSearchInput")?.value || "").trim().toLowerCase();
  const dayFilter = parseInt(document.getElementById("courseDayFilterSelect")?.value || "0", 10);

  const filtered = state.courses
    .filter((c) => {
      if (dayFilter >= 1 && dayFilter <= 7 && Number(c.day_of_week) !== dayFilter) {
        return false;
      }
      if (keyword) {
        const hay = `${c.name || ""} ${c.teacher || ""} ${c.location || ""}`.toLowerCase();
        return hay.includes(keyword);
      }
      return true;
    })
    .sort((a, b) => {
      if (a.day_of_week !== b.day_of_week) return a.day_of_week - b.day_of_week;
      if (a.start_period !== b.start_period) return a.start_period - b.start_period;
      return String(a.name).localeCompare(String(b.name));
    });

  if (filtered.length === 0) {
    container.innerHTML = `<div class="empty-state">${
      state.courses.length === 0
        ? "当前还没有添加任何固定课程。可以在上方表单直接添加，或点击顶部「📥 导入课表 (.ics/.json)」！"
        : "没有匹配筛选条件的课程。"
    }</div>`;
    return;
  }

  // 按课程名称聚合同一门课的所有时段（方案 A：聚合卡片 + 内嵌全部时段列表）
  const groupedMap = new Map();
  for (const c of filtered) {
    const keyName = (c.name || "未命名课程").trim();
    if (!groupedMap.has(keyName)) {
      groupedMap.set(keyName, []);
    }
    groupedMap.get(keyName).push(c);
  }

  container.innerHTML = "";
  const pt = state.config.period_times || DEFAULT_PERIOD_TIMES;

  for (const [courseName, slots] of groupedMap.entries()) {
    const firstSlot = slots[0];
    const color = firstSlot.color || "#4F46E5";

    // 提取这门课汇总的教师与总周次范围
    const teachersSet = new Set();
    const locationsSet = new Set();
    const allWeeksSet = new Set();

    slots.forEach((s) => {
      const { cleanLoc, cleanTeacher } = normalizeLocationAndTeacher(s.location, s.teacher);
      if (cleanTeacher) teachersSet.add(cleanTeacher);
      if (cleanLoc) locationsSet.add(cleanLoc);
      if (Array.isArray(s.weeks)) s.weeks.forEach((w) => allWeeksSet.add(Number(w)));
    });

    const teachersStr = Array.from(teachersSet).join("、") || "未填";
    const defaultLoc = Array.from(locationsSet)[0] || "";
    const defaultTeacher = Array.from(teachersSet)[0] || "";
    const totalWeeksSummary = formatWeeksSummary(Array.from(allWeeksSet));

    const groupCard = document.createElement("div");
    groupCard.className = "course-group-card";
    groupCard.style.borderLeft = `4px solid ${color}`;

    groupCard.innerHTML = `
      <div class="course-group-header">
        <div class="course-group-title-area">
          <span class="course-color-dot" style="background-color: ${escapeHtml(color)};"></span>
          <span class="event-title-text">${escapeHtml(courseName)}</span>
          <span class="course-slot-count-badge">共 ${slots.length} 个时段</span>
          <span class="course-total-weeks-badge">📅 总周次：${escapeHtml(totalWeeksSummary)}</span>
          <span class="course-teacher-summary">👤 教师：${escapeHtml(teachersStr)}</span>
        </div>
        <div class="course-group-actions">
          <button type="button" class="btn btn-outline btn-xs add-slot-for-course-btn" title="为该课程新增一个上课时段/不同周次">
            ＋ 增加时段/周次
          </button>
          <button type="button" class="btn btn-danger btn-xs delete-whole-course-btn" title="删除该课程下的全部时段">
            🗑️ 整门删除
          </button>
        </div>
      </div>
      <div class="course-group-slots-list"></div>
    `;

    // 点击「＋ 增加时段/周次」预填该课程名、教师、地点和颜色
    groupCard.querySelector(".add-slot-for-course-btn").addEventListener("click", () => {
      openCourseModal(null, {
        name: courseName,
        teacher: defaultTeacher,
        location: defaultLoc,
        color,
        day_of_week: firstSlot.day_of_week || 1,
        start_period: firstSlot.start_period || 1,
        end_period: firstSlot.end_period || 2,
      });
    });

    // 点击「🗑️ 整门删除」二次确认删除该门课的所有时段
    const delWholeBtn = groupCard.querySelector(".delete-whole-course-btn");
    delWholeBtn.addEventListener("click", async () => {
      if (slots.length > 1 && delWholeBtn.dataset.confirming !== "true") {
        delWholeBtn.dataset.confirming = "true";
        delWholeBtn.textContent = `⚠️ 确认删 ${slots.length} 个时段？`;
        setTimeout(() => {
          delWholeBtn.dataset.confirming = "false";
          delWholeBtn.textContent = "🗑️ 整门删除";
        }, 3000);
        return;
      }
      try {
        const ids = slots.map((s) => s.id);
        const res = await callBridgeApi("course/delete", "POST", { ids });
        const data = res?.data || res;
        if (Array.isArray(data?.events)) state.events = data.events;
        showToast(`已删除《${courseName}》的全部 ${slots.length} 个时段`, "success");
        await loadOverview(true);
        renderEventsList();
      } catch (err) {
        showToast(`删除失败: ${err.message || err}`, "error");
      }
    });

    // 渲染该门课程下属的每一个时段胶囊行
    const slotsContainer = groupCard.querySelector(".course-group-slots-list");
    for (const c of slots) {
      const dayName = WEEKDAY_NAMES[c.day_of_week] || `周${c.day_of_week}`;
      const pText =
        c.start_period === c.end_period
          ? `第 ${c.start_period} 节`
          : `第 ${c.start_period}-${c.end_period} 节`;
      const startT = pt[String(c.start_period)]?.start || "08:00";
      const endT = pt[String(c.end_period)]?.end || "09:40";
      const weeksText = formatWeeksSummary(c.weeks);
      const isCurWeekActive =
        Array.isArray(c.weeks) && c.weeks.map(Number).includes(state.selectedWeek);
      const { cleanLoc, cleanTeacher } = normalizeLocationAndTeacher(c.location, c.teacher);

      const slotItem = document.createElement("div");
      slotItem.className = "course-slot-subrow";
      slotItem.innerHTML = `
        <div class="course-slot-left">
          <span class="slot-time-badge">
            <strong>${escapeHtml(dayName)} · ${escapeHtml(pText)}</strong>
            <span class="slot-clock-sub">(${escapeHtml(startT)}-${escapeHtml(endT)})</span>
          </span>
          <span class="event-type-tag ${isCurWeekActive ? "custom" : ""}" style="${
        !isCurWeekActive
          ? "background: var(--bg-surface); color: var(--text-muted); border: 1px solid var(--border-color);"
          : ""
      }">
            📅 ${escapeHtml(weeksText)}${isCurWeekActive ? " (本周上课)" : ""}
          </span>
          <span class="slot-meta-text">📍 地点：${escapeHtml(cleanLoc || "未填")}</span>
          ${
            teachersSet.size > 1 && cleanTeacher
              ? `<span class="slot-meta-text">👤 教师：${escapeHtml(cleanTeacher)}</span>`
              : ""
          }
        </div>
        <div class="course-slot-actions">
          <div class="adv-custom-wrap" title="${c.custom_advance ? "已单独定制提前分钟（不随全局设置改变）" : "当前跟随设置页全局默认提前分钟"}">
            <span>提前</span>
            <input type="number" class="form-input adv-min-input slot-advance-input" min="0" max="180" value="${
              c.advance_min !== undefined && c.advance_min !== null ? Number(c.advance_min) : 30
            }" list="advMinPresets" />
            <span>分</span>
          </div>
          ${
            c.custom_advance
              ? `<span class="custom-adv-badge" title="单独定制，不随全局默认变化">自定义</span>
                 <button type="button" class="btn btn-ghost btn-xs btn-reset-adv slot-reset-adv-btn" title="恢复跟随全局默认">↺</button>`
              : ""
          }
          <label class="switch-pill" title="长期课表默认闹钟开关">
            <input type="checkbox" class="slot-remind-switch" ${c.remind !== false ? "checked" : ""} />
            <span class="slider"></span>
          </label>
          <button type="button" class="btn btn-outline btn-xs edit-slot-btn">
            ✏️ 编辑时段/周次
          </button>
          <button type="button" class="btn btn-ghost btn-xs delete-slot-btn" title="仅删除这一个时段">
            ✕ 移除时段
          </button>
        </div>
      `;

      slotItem.querySelector(".slot-remind-switch").addEventListener("change", (ev) => {
        toggleCourseRemind(c.id, ev.target.checked, null, "course");
      });
      slotItem.querySelector(".slot-advance-input").addEventListener("change", (ev) => {
        const val = parseAdvanceMinutes(ev.target.value, 30);
        ev.target.value = String(val);
        toggleCourseRemind(c.id, null, val, "course");
      });
      slotItem.querySelector(".slot-reset-adv-btn")?.addEventListener("click", () => {
        resetCourseAdvanceToDefault(c.id);
      });
      slotItem.querySelector(".edit-slot-btn").addEventListener("click", () => {
        openCourseModal(c);
      });

      slotItem.querySelector(".delete-slot-btn").addEventListener("click", async () => {
        try {
          const res = await callBridgeApi("course/delete", "POST", { id: c.id });
          const data = res?.data || res;
          if (Array.isArray(data?.events)) state.events = data.events;
          showToast(`已移除《${courseName}》的 ${dayName}${pText} 时段`, "success");
          await loadOverview(true);
          renderEventsList();
        } catch (err) {
          showToast(`删除失败: ${err.message || err}`, "error");
        }
      });

      slotsContainer.appendChild(slotItem);
    }

    container.appendChild(groupCard);
  }
}

// ==================== 课表导入 (.ics / .json) ====================

function handleLocalFileSelected(file) {
  if (!file) return;
  const nameEl = document.getElementById("selectedFileName");
  const typeSelect = document.getElementById("importFileTypeSelect");
  const textarea = document.getElementById("importContentTextarea");

  nameEl.textContent = `已选择文件：${file.name} (${(file.size / 1024).toFixed(1)} KB)`;

  const lower = file.name.toLowerCase();
  if (lower.endsWith(".json")) {
    typeSelect.value = "json";
  } else if (lower.endsWith(".ics")) {
    typeSelect.value = "ics";
  }

  const reader = new FileReader();
  reader.onload = (ev) => {
    textarea.value = String(ev.target?.result || "");
  };
  reader.onerror = () => {
    showToast("读取本地文件失败", "error");
  };
  reader.readAsText(file, "utf-8");
}

async function handleConfirmImport() {
  const file_type = document.getElementById("importFileTypeSelect").value;
  const mode = document.getElementById("importModeSelect").value;
  const content = document.getElementById("importContentTextarea").value.trim();

  if (!content) {
    showToast("请先选择本地 .ics / .json 文件或粘贴课表内容", "error");
    return;
  }

  const btn = document.getElementById("confirmImportBtn");
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "⏳ 正在解析导入...";

  try {
    const res = await callBridgeApi("import", "POST", {
      file_type,
      content,
      mode,
    });
    const msg = res?.message || res?.data?.message || "课表导入成功";
    showToast(msg, "success");
    closeModal("importModal");
    await loadOverview(true);
  } catch (err) {
    showToast(`导入失败: ${err.message || err}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

// ==================== 学期与作息时间设置 ====================

function openConfigModal() {
  document.getElementById("cfgSemesterName").value = state.config.semester_name || "";
  document.getElementById("cfgStartDate").value = state.config.start_date || "2026-09-07";
  document.getElementById("cfgTotalWeeks").value = String(state.config.total_weeks || 20);
  document.getElementById("cfgEnableReminder").checked = Boolean(state.config.enable_reminder);
  document.getElementById("cfgRemindMinutes").value = String(
    state.config.remind_advance_minutes || 15
  );

  // 深拷贝一份当前 period_times 到草稿
  state.editingPeriodsDraft = JSON.parse(
    JSON.stringify(state.config.period_times || DEFAULT_PERIOD_TIMES)
  );
  renderPeriodsConfigInputs();

  document.getElementById("configModal").style.display = "flex";
}

function renderPeriodsConfigInputs() {
  const container = document.getElementById("periodsConfigList");
  container.innerHTML = "";

  const nums = getSortedPeriodNumbers(state.editingPeriodsDraft);
  for (const p of nums) {
    const item = state.editingPeriodsDraft[String(p)] || { start: "08:00", end: "08:45" };
    const row = document.createElement("div");
    row.className = "period-config-item";
    row.dataset.period = String(p);
    row.innerHTML = `
      <div class="period-config-label">第 ${p} 节</div>
      <input type="time" class="form-input period-start-input" value="${item.start}" required />
      <span>~</span>
      <input type="time" class="form-input period-end-input" value="${item.end}" required />
    `;
    container.appendChild(row);
  }
}

function syncPeriodsDraftFromInputs() {
  const rows = document.querySelectorAll("#periodsConfigList .period-config-item");
  const updated = {};
  rows.forEach((row) => {
    const p = row.dataset.period;
    const start = row.querySelector(".period-start-input")?.value || "08:00";
    const end = row.querySelector(".period-end-input")?.value || "08:45";
    updated[String(p)] = { start, end };
  });
  state.editingPeriodsDraft = updated;
}

async function handleSaveConfig(e) {
  e.preventDefault();
  syncPeriodsDraftFromInputs();

  const semester_name = document.getElementById("cfgSemesterName").value.trim();
  const start_date = document.getElementById("cfgStartDate").value;
  const total_weeks = parseInt(document.getElementById("cfgTotalWeeks").value, 10) || 20;
  const enable_reminder = document.getElementById("cfgEnableReminder").checked;
  const remind_advance_minutes =
    parseInt(document.getElementById("cfgRemindMinutes").value, 10) || 15;

  if (!semester_name || !start_date) {
    showToast("请完整填写学期名称与第一周周一日期", "error");
    return;
  }

  try {
    await callBridgeApi("config/save", "POST", {
      semester_name,
      start_date,
      total_weeks,
      enable_reminder,
      remind_advance_minutes,
      period_times: state.editingPeriodsDraft,
    });
    showToast("学期与作息时间已保存", "success");
    closeModal("configModal");
    await loadOverview(false);
  } catch (err) {
    showToast(`保存配置失败: ${err.message || err}`, "error");
  }
}

// ==================== Tab 2：临时日程与调课管理 ====================

function populateTargetCoursesSelect() {
  const sel = document.getElementById("evtTargetCourse");
  if (!sel) return;
  sel.innerHTML = `<option value="">-- 选择要标记停课的固定课程 --</option>`;

  for (const c of state.courses) {
    const opt = document.createElement("option");
    opt.value = c.id;
    opt.dataset.name = c.name;
    opt.dataset.location = c.location || "";
    opt.textContent = `${c.name} (${WEEKDAY_NAMES[c.day_of_week]} 第${c.start_period}-${c.end_period}节)`;
    sel.appendChild(opt);
  }
}

function calculateWeekFromDateStr(ymdStr) {
  const target = parseDateYMD(ymdStr);
  const start = parseDateYMD(state.config.start_date);
  const diffDays = Math.floor((target.getTime() - start.getTime()) / (1000 * 3600 * 24));
  const weekNum = Math.floor(diffDays / 7) + 1;
  const jsDay = target.getDay();
  const isoDay = jsDay === 0 ? 7 : jsDay;
  return { weekNum, weekdayName: WEEKDAY_NAMES[isoDay] };
}

function renderEventsList() {
  const container = document.getElementById("eventsListContainer");
  const counterEl = document.getElementById("eventsCounter");
  const pendingCount = state.events.filter((e) => e.type === "custom_event" && !e.done).length;
  counterEl.textContent = String(pendingCount);

  const todayStr = formatDateYMD(new Date());
  const filtered = state.events.filter((e) => {
    if (state.eventFilter === "today") return e.date === todayStr;
    if (state.eventFilter === "pending") return e.type === "custom_event" && !e.done && e.date >= todayStr;
    if (state.eventFilter === "done") return e.type === "custom_event" && Boolean(e.done);
    if (state.eventFilter === "cancel") return e.type === "cancel_course" || e.type === "makeup_course";
    return true;
  });

  if (!filtered.length) {
    container.innerHTML = `<div class="empty-state">当前筛选下暂无日程或调课记录。可在上方添加，或在聊天中随口对 AI 说出你的安排！</div>`;
    return;
  }

  const sorted = [...filtered].sort((a, b) => {
    const keyA = `${a.date || ""} ${a.start_time || "00:00"}`;
    const keyB = `${b.date || ""} ${b.start_time || "00:00"}`;
    return state.eventsSortDesc ? keyB.localeCompare(keyA) : keyA.localeCompare(keyB);
  });

  container.innerHTML = "";
  for (const evt of sorted) {
    const { weekNum, weekdayName } = calculateWeekFromDateStr(evt.date);
    const isCancel = evt.type === "cancel_course";
    const isMakeup = evt.type === "makeup_course";
    const isCourseAdjust = isCancel || isMakeup;
    const rawGroupId = String(evt.reschedule_group_id || "");
    const hasRescheduleGroup = Boolean(
      rawGroupId && (isMakeup || evt.target_date || !rawGroupId.startsWith("hol_"))
    );
    const isHolidayCancel = Boolean(isCancel && !hasRescheduleGroup && (rawGroupId.startsWith("hol_") || String(evt.note || "").includes("假")));
    const tagClass = isCancel ? "cancel" : isMakeup ? "makeup" : "custom";
    const tagLabel = isCancel
      ? hasRescheduleGroup
        ? "↪️ 调课停课"
        : isHolidayCancel
        ? "🏖️ 放假/请假"
        : "🚫 停课标记"
      : isMakeup
      ? "🔄 调入补课"
      : evt.done
      ? "✅ 已完成"
      : "📌 单次日程";

    const timePart =
      evt.start_time && evt.end_time
        ? `🕒 ${escapeHtml(evt.start_time)} - ${escapeHtml(evt.end_time)}`
        : evt.start_time
        ? `🕒 ${escapeHtml(evt.start_time)}`
        : "🕒 全天";
    const locPart = evt.location ? `📍 ${escapeHtml(evt.location)}` : "";
    const notePart = evt.note ? `💬 ${escapeHtml(evt.note)}` : "";
    const isDdl = !isCourseAdjust && (Boolean(evt.is_important) || Number(evt.remind_days_before || 0) > 0);
    let ddlBadgeHtml = "";
    if (isDdl && !evt.done && evt.date) {
      const todayYmd = formatDateYMD(new Date());
      if (evt.date >= todayYmd) {
        const diffDays = Math.round((parseDateYMD(evt.date) - parseDateYMD(todayYmd)) / 86400000);
        const dayHint = diffDays === 0 ? "今天" : `剩${diffDays}天`;
        const preHint = Number(evt.remind_days_before || 0) > 0 ? `·提前${evt.remind_days_before}天` : "";
        ddlBadgeHtml = `<span class="ddl-badge">⭐ DDL · ${dayHint}${preHint}</span>`;
      }
    }

    const row = document.createElement("div");
    row.className = `event-row ${evt.done ? "is-muted-done" : ""}`;
    row.innerHTML = `
      <div class="event-row-left">
        <div class="event-date-pill">
          ${escapeHtml(evt.date)}
          <span class="event-week-sub">${weekdayName} · 第${weekNum}周</span>
        </div>
        <div class="event-info-main">
          <div class="event-title-line">
            <span class="event-type-tag ${tagClass}">${tagLabel}</span>
            <span class="event-title-text">${escapeHtml(evt.title)}</span>
            ${ddlBadgeHtml}
          </div>
          <div class="event-meta-line">
            ${timePart ? `<span>${timePart}</span>` : ""}
            ${locPart ? `<span>${locPart}</span>` : ""}
            ${notePart ? `<span>${notePart}</span>` : ""}
          </div>
        </div>
      </div>
      <div class="timeline-controls">
        ${
          !isCourseAdjust
            ? `
          <div class="adv-custom-wrap" title="${evt.custom_advance ? "已单独定制提前分钟" : "跟随设置页全局默认提前分钟"}">
            <span>提前</span>
            <input type="number" class="form-input adv-min-input evt-adv-input" min="0" max="180" value="${
              evt.advance_min !== undefined && evt.advance_min !== null ? Number(evt.advance_min) : 30
            }" list="advMinPresets" />
            <span>分</span>
          </div>
          ${
            evt.custom_advance
              ? `<span class="custom-adv-badge" title="单独定制，不随全局默认变化">自定义</span>
                 <button type="button" class="btn btn-ghost btn-xs btn-reset-adv evt-reset-adv-btn" title="恢复跟随全局默认">↺</button>`
              : ""
          }
          <label class="switch-pill" title="该日程独立提醒开关">
            <input type="checkbox" class="evt-remind-switch" ${evt.remind !== false ? "checked" : ""} />
            <span class="slider"></span>
          </label>
          <button type="button" class="btn btn-outline btn-xs edit-evt-btn">
            ✏️ 编辑
          </button>
          <button type="button" class="btn btn-outline btn-xs toggle-done-evt-btn">
            ${evt.done ? "恢复待办" : "✓ 完成"}
          </button>
        `
            : ""
        }
        <button type="button" class="btn ${hasRescheduleGroup ? "btn-outline" : "btn-danger"} btn-sm delete-evt-btn" data-id="${escapeHtml(evt.id)}">
          ${hasRescheduleGroup ? "↩️ 撤销调课" : "删除"}
        </button>
      </div>
    `;

    if (!isCourseAdjust) {
      row.querySelector(".evt-remind-switch").addEventListener("change", (ev) => {
        toggleScheduleItem(evt.id, { remind: ev.target.checked });
      });
      row.querySelector(".evt-adv-input").addEventListener("change", (ev) => {
        const val = parseAdvanceMinutes(ev.target.value, 30);
        ev.target.value = String(val);
        toggleScheduleItem(evt.id, { advance_min: val });
      });
      row.querySelector(".evt-reset-adv-btn")?.addEventListener("click", () => {
        toggleScheduleItem(evt.id, { reset_advance: true });
      });
      row.querySelector(".edit-evt-btn").addEventListener("click", () => {
        openEditEventModal(evt);
      });
      row.querySelector(".toggle-done-evt-btn").addEventListener("click", () => {
        toggleScheduleItem(evt.id, { done: !evt.done });
      });
    }

    row.querySelector(".delete-evt-btn").addEventListener("click", async () => {
      if (hasRescheduleGroup) {
        await handleUndoReschedule(evt.reschedule_group_id || evt.id, evt.title);
        return;
      }
      try {
        const res = await callBridgeApi("events/save", "POST", {
          action: "delete",
          event: { id: evt.id },
        });
        const data = res?.data || res;
        if (Array.isArray(data?.trash)) state.trash = data.trash;
        renderTrashList();
        showToast(`已移入回收站：${evt.title}`, "success");
        await Promise.all([loadEvents(), loadDayOverview()]);
      } catch (err) {
        showToast(`移入回收站失败: ${err.message || err}`, "error");
      }
    });

    container.appendChild(row);
  }
}

async function handleQuickEventSubmit(e) {
  e.preventDefault();
  const date = document.getElementById("evtDate").value;
  const type = document.getElementById("evtType").value;
  const target_course_id = document.getElementById("evtTargetCourse").value || null;
  const title = document.getElementById("evtTitle").value.trim();
  const start_time = document.getElementById("evtStartTime").value.trim();
  const end_time = document.getElementById("evtEndTime").value.trim();
  const location = document.getElementById("evtLocation").value.trim();
  const note = document.getElementById("evtNote").value.trim();
  const remind = document.getElementById("evtRemind") ? document.getElementById("evtRemind").checked : true;
  const advance_min = document.getElementById("evtAdvance")
    ? parseAdvanceMinutes(document.getElementById("evtAdvance").value, state.settings?.default_schedule_advance_min ?? 30)
    : 30;
  const is_important = Boolean(document.getElementById("evtImportant")?.checked);
  const remind_days_before = Math.max(0, Math.min(30, parseInt(document.getElementById("evtRemindDays")?.value || "0", 10) || 0));

  if (!date || !title) {
    showToast("请填写生效日期与标题", "error");
    return;
  }

  try {
    await callBridgeApi("events/save", "POST", {
      action: "save",
      event: {
        date,
        type,
        target_course_id: type === "cancel_course" ? target_course_id : null,
        title,
        start_time,
        end_time,
        location,
        note,
        remind: type === "cancel_course" ? false : remind,
        advance_min,
        is_important: type === "cancel_course" ? false : is_important,
        remind_days_before: type === "cancel_course" ? 0 : remind_days_before,
      },
    });
    showToast("日程/调课记录已保存", "success");
    document.getElementById("evtTitle").value = "";
    document.getElementById("evtNote").value = "";
    if (document.getElementById("evtImportant")) document.getElementById("evtImportant").checked = false;
    if (document.getElementById("evtRemindDays")) document.getElementById("evtRemindDays").value = "0";
    await Promise.all([loadEvents(), loadDayOverview()]);
  } catch (err) {
    showToast(`保存日程失败: ${err.message || err}`, "error");
  }
}

// ==================== 模态框与事件绑定 ====================

// ==================== 多份课表档案管理 (Profiles) ====================

function applyProfilesResponse(res) {
  const payload = res?.data && res.data.profiles ? res.data : res;
  if (payload && Array.isArray(payload.profiles)) {
    state.profiles = payload.profiles;
  }
  if (payload && payload.active_profile_id) {
    state.activeProfileId = payload.active_profile_id;
  }
  if (payload && payload.config) {
    state.config = payload.config;
  }
  if (payload && Array.isArray(payload.courses)) {
    state.courses = payload.courses;
  }
  if (payload && Array.isArray(payload.events)) {
    state.events = payload.events;
  }
  if (payload && typeof payload.current_week === "number") {
    state.currentWeek = payload.current_week;
  }
  if (payload && payload.advance_sync) {
    state.advanceSync = payload.advance_sync;
  }
  const totalW = Math.max(1, Number(state.config.total_weeks) || 20);
  state.selectedWeek = Math.min(Math.max(1, state.currentWeek), totalW);

  renderTopbar();
  renderProfilesList();
  renderScheduleGrid();
  renderAllCoursesList();
  populateTargetCoursesSelect();
  renderEventsList();
  renderAdvanceSyncStatus();
}

async function handleSwitchProfile(profileId) {
  if (!profileId || profileId === state.activeProfileId) return;
  try {
    const res = await callBridgeApi("profiles", "POST", {
      action: "switch",
      id: profileId,
    });
    const msg = res?.message || res?.data?.message || "已切换课表";
    showToast(msg, "success");
    applyProfilesResponse(res);
  } catch (err) {
    showToast(`切换课表失败: ${err.message || err}`, "error");
  }
}

async function handleCreateProfileSubmit(e) {
  e.preventDefault();
  const name = document.getElementById("newProfileName").value.trim();
  const start_date = document.getElementById("newProfileStartDate").value || "2026-09-07";
  const total_weeks = parseInt(document.getElementById("newProfileTotalWeeks").value, 10) || 20;
  const copy_from_current = document.getElementById("newProfileCopyCurrent").checked;

  if (!name) {
    showToast("请输入新课表的名称", "error");
    return;
  }

  try {
    const res = await callBridgeApi("profiles", "POST", {
      action: "create",
      name,
      semester_name: name,
      start_date,
      total_weeks,
      copy_from_current,
    });
    const msg = res?.message || res?.data?.message || `已新建并切换到课表《${name}》`;
    showToast(msg, "success");
    document.getElementById("newProfileName").value = "";
    document.getElementById("newProfileCopyCurrent").checked = false;
    applyProfilesResponse(res);
  } catch (err) {
    showToast(`新建课表失败: ${err.message || err}`, "error");
  }
}

function renderProfilesList() {
  const container = document.getElementById("profilesListContainer");
  if (!container) return;

  container.innerHTML = "";
  for (const p of state.profiles) {
    const isActive = p.id === state.activeProfileId || p.is_active;
    const row = document.createElement("div");
    row.className = "event-row";
    row.innerHTML = `
      <div class="event-row-left" style="align-items: center;">
        <div class="event-date-pill" style="border-left: 4px solid ${
          isActive ? "var(--primary)" : "var(--border-strong)"
        };">
          ${isActive ? "✅ 当前使用" : "🗂️ 课表档案"}
          <span class="event-week-sub">${p.course_count ?? 0} 门课程</span>
        </div>
        <div class="event-info-main" style="flex: 1;">
          <div class="event-title-line">
            <input
              type="text"
              class="form-input profile-rename-input"
              value="${escapeHtml(p.name)}"
              style="max-width: 220px; font-weight: 700;"
              title="修改课表名称后点击右侧「保存名称」"
            />
            <button type="button" class="btn btn-ghost btn-xs save-profile-name-btn">
              💾 保存名称
            </button>
          </div>
          <div class="event-meta-line">
            <span>学期标识：${escapeHtml(p.semester_name || p.name)}</span>
          </div>
        </div>
      </div>
      <div style="display: flex; gap: 6px; align-items: center;">
        ${
          !isActive
            ? `<button type="button" class="btn btn-primary btn-sm switch-profile-btn">切换使用</button>`
            : `<span class="week-badge">正在使用中</span>`
        }
        ${
          state.profiles.length > 1
            ? `<button type="button" class="btn btn-danger btn-sm delete-profile-btn">🗑️ 删除</button>`
            : ""
        }
      </div>
    `;

    const renameInput = row.querySelector(".profile-rename-input");
    row.querySelector(".save-profile-name-btn").addEventListener("click", async () => {
      const newName = renameInput.value.trim();
      if (!newName) {
        showToast("课表名称不能为空", "error");
        return;
      }
      try {
        const res = await callBridgeApi("profiles", "POST", {
          action: "rename",
          id: p.id,
          name: newName,
        });
        showToast(`已重命名为《${newName}》`, "success");
        applyProfilesResponse(res);
      } catch (err) {
        showToast(`重命名失败: ${err.message || err}`, "error");
      }
    });

    const switchBtn = row.querySelector(".switch-profile-btn");
    if (switchBtn) {
      switchBtn.addEventListener("click", () => handleSwitchProfile(p.id));
    }

    const delBtn = row.querySelector(".delete-profile-btn");
    if (delBtn) {
      delBtn.addEventListener("click", async () => {
        if (delBtn.dataset.confirming !== "true") {
          delBtn.dataset.confirming = "true";
          delBtn.textContent = "⚠️ 确认删除？";
          setTimeout(() => {
            delBtn.dataset.confirming = "false";
            delBtn.textContent = "🗑️ 删除";
          }, 3000);
          return;
        }
        try {
          const res = await callBridgeApi("profiles", "POST", {
            action: "delete",
            id: p.id,
          });
          showToast(`已删除课表《${p.name}》`, "success");
          applyProfilesResponse(res);
        } catch (err) {
          showToast(`删除课表失败: ${err.message || err}`, "error");
        }
      });
    }

    container.appendChild(row);
  }
}

// ==================== 导出课表 (.ics / .json) ====================

async function fetchExportData(profileId = "") {
  const file_type = document.getElementById("exportFormatSelect")?.value || "ics";
  const include_events = document.getElementById("exportIncludeEvents")?.checked ?? true;
  const res = await callBridgeApi("export", "POST", {
    file_type,
    profile_id: profileId || state.activeProfileId,
    include_events,
  });
  return res?.data && res.data.content !== undefined ? res.data : res;
}

function triggerBrowserDownload(filename, content, mime = "text/plain;charset=utf-8") {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => {
    a.remove();
    URL.revokeObjectURL(url);
  }, 200);
}

async function handleGenerateExportPreview() {
  const textarea = document.getElementById("exportPreviewTextarea");
  if (!textarea) return null;
  try {
    textarea.value = "正在生成导出内容...";
    const data = await fetchExportData();
    textarea.value = data.content || "";
    return data;
  } catch (err) {
    textarea.value = "";
    showToast(`生成导出内容失败: ${err.message || err}`, "error");
    return null;
  }
}

async function handleDownloadExportFile() {
  const data = await handleGenerateExportPreview();
  if (!data || !data.content) return;
  triggerBrowserDownload(
    data.filename || "schedule.ics",
    data.content,
    data.mime || "text/plain;charset=utf-8"
  );
  showToast(`已生成并开始下载：${data.filename}`, "success");
}

async function handleCopyExportContent() {
  const textarea = document.getElementById("exportPreviewTextarea");
  if (!textarea.value || textarea.value === "正在生成导出内容...") {
    await handleGenerateExportPreview();
  }
  const text = textarea.value;
  if (!text) return;

  try {
    await navigator.clipboard.writeText(text);
    showToast("导出内容已复制到剪贴板！", "success");
  } catch (_) {
    textarea.select();
    document.execCommand("copy");
    showToast("导出内容已复制到剪贴板！", "success");
  }
}

function closeModal(modalId) {
  const el = document.getElementById(modalId);
  if (el) el.style.display = "none";
}

function switchMainTab(tabId) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabId);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === tabId);
  });
}

function bindUIEvents() {
  // 关闭模态框按钮
  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => {
      closeModal(btn.dataset.close);
    });
  });

  // 顶部主导航 Tab 切换（今日 / 日程 / 课表 / 设置）
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchMainTab(btn.dataset.tab);
    });
  });

  document.getElementById("topJudgeBadgeBtn")?.addEventListener("click", () => {
    switchMainTab("tab-proactive");
  });

  // 日程中心二级切换（单次日程 / 每日任务 / 备忘录）
  document.querySelectorAll(".evt-subtab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const subId = btn.dataset.subtab;
      document.querySelectorAll(".evt-subtab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".evt-subpanel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(subId)?.classList.add("active");
    });
  });

  // 课表中心二级切换（周课表网格 / 全部课程）
  document.querySelectorAll(".tt-subtab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const subId = btn.dataset.ttSubtab;
      document.querySelectorAll(".tt-subtab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tt-subpanel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(subId)?.classList.add("active");
      const weekGrp = document.getElementById("weekSelectorGroup");
      if (weekGrp) {
        weekGrp.style.display = subId === "sub-tt-grid" ? "flex" : "none";
      }
    });
  });

  // 课表工具下拉菜单
  const toolsBtn = document.getElementById("timetableToolsBtn");
  const toolsMenu = document.getElementById("timetableToolsMenu");
  if (toolsBtn && toolsMenu) {
    toolsBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      toolsMenu.style.display = toolsMenu.style.display === "none" ? "flex" : "none";
    });
    toolsMenu.querySelectorAll(".dropdown-item").forEach((item) => {
      item.addEventListener("click", () => {
        toolsMenu.style.display = "none";
      });
    });
    document.addEventListener("click", () => {
      toolsMenu.style.display = "none";
    });
  }

  // 今日极简工具：记日程弹窗 & AI视角抽屉 & 今日全部静音
  document.getElementById("openQuickScheduleModalBtn")?.addEventListener("click", () => {
    const tqsAdv = document.getElementById("tqsAdvance");
    if (tqsAdv) tqsAdv.value = String(state.settings?.default_schedule_advance_min ?? 30);
    document.getElementById("quickScheduleModal").style.display = "flex";
    document.getElementById("tqsTitle")?.focus();
  });

  document.getElementById("toggleMuteDayBtn")?.addEventListener("click", handleToggleMuteDay);

  // 分模块独立提醒开关（课程 / 日程 / 每日任务）
  document.getElementById("ttCourseRemindToggle")?.addEventListener("change", (e) => {
    saveModuleToggleSetting("enable_course_reminders", e.target.checked, "固定课程提醒");
  });
  document.getElementById("evtScheduleRemindToggle")?.addEventListener("change", (e) => {
    saveModuleToggleSetting("enable_schedule_reminders", e.target.checked, "单次日程提醒");
  });
  document.getElementById("evtDailyRemindToggle")?.addEventListener("change", (e) => {
    saveModuleToggleSetting("enable_daily_task_reminders", e.target.checked, "每日任务必达提醒");
  });

  // 批量管理全部课程提醒弹窗
  document.getElementById("openBatchCourseRemindBtn")?.addEventListener("click", () => {
    const inp = document.getElementById("batchCourseAdvanceInput");
    if (inp) inp.value = String(state.settings?.default_course_advance_min ?? 30);
    document.getElementById("batchCourseRemindModal").style.display = "flex";
  });
  document.getElementById("batchCourseAllOnBtn")?.addEventListener("click", () => {
    handleBatchCourseRemind({ remind: true });
  });
  document.getElementById("batchCourseAllOffBtn")?.addEventListener("click", () => {
    handleBatchCourseRemind({ remind: false });
  });
  document.getElementById("batchCourseApplyAdvBtn")?.addEventListener("click", () => {
    const val = parseAdvanceMinutes(document.getElementById("batchCourseAdvanceInput")?.value, 30);
    handleBatchCourseRemind({ advance_min: val });
  });
  document.getElementById("batchCourseResetDefaultBtn")?.addEventListener("click", () => {
    handleBatchCourseRemind({ reset_advance: true });
  });
  document.getElementById("resetAllCourseAdvBtn")?.addEventListener("click", () => {
    handleBatchCourseRemind({ reset_advance: true });
  });
  document.getElementById("resetAllSchedAdvBtn")?.addEventListener("click", handleBatchResetSchedulesAdvance);

  document.getElementById("toggleAiBannerBtn")?.addEventListener("click", () => {
    const drawer = document.getElementById("aiBannerDrawer");
    if (drawer) {
      drawer.style.display = drawer.style.display === "none" ? "block" : "none";
    }
  });

  document.getElementById("toggleQuickEventFormBtn")?.addEventListener("click", () => {
    const box = document.getElementById("quickEventFormCard");
    if (box) {
      box.style.display = box.style.display === "none" ? "block" : "none";
    }
  });

  // 周次切换
  document.getElementById("weekSelect").addEventListener("change", (e) => {
    state.selectedWeek = parseInt(e.target.value, 10) || 1;
    state.slotFocusedCourseId = {};
    renderScheduleGrid();
  });

  document.getElementById("prevWeekBtn").addEventListener("click", () => {
    if (state.selectedWeek > 1) {
      state.selectedWeek -= 1;
      state.slotFocusedCourseId = {};
      document.getElementById("weekSelect").value = String(state.selectedWeek);
      renderScheduleGrid();
    }
  });

  document.getElementById("nextWeekBtn").addEventListener("click", () => {
    const totalW = Math.max(1, Number(state.config.total_weeks) || 20);
    if (state.selectedWeek < totalW) {
      state.selectedWeek += 1;
      state.slotFocusedCourseId = {};
      document.getElementById("weekSelect").value = String(state.selectedWeek);
      renderScheduleGrid();
    }
  });

  document.getElementById("jumpCurrentWeekBtn").addEventListener("click", () => {
    const totalW = Math.max(1, Number(state.config.total_weeks) || 20);
    state.selectedWeek = Math.min(Math.max(1, state.currentWeek), totalW);
    state.slotFocusedCourseId = {};
    document.getElementById("weekSelect").value = String(state.selectedWeek);
    renderScheduleGrid();
  });

  // 顶部“启用主动陪伴与提醒引擎”热切换开关
  const topReminderToggle = document.getElementById("topReminderToggle");
  if (topReminderToggle) {
    topReminderToggle.addEventListener("change", async (e) => {
      const enable_proactive_reminder = e.target.checked;
      try {
        const res = await callBridgeApi("proactive/settings", "POST", {
          action: "save",
          enable_proactive_reminder,
        });
        const payload = res?.data || res;
        if (payload?.settings) state.settings = { ...state.settings, ...payload.settings };
        if (typeof payload?.proactive_running === "boolean") state.proactiveRunning = payload.proactive_running;
        renderTopbar();
        renderProactiveTab();
        showToast(
          enable_proactive_reminder
            ? "已启动主动提醒与判断模型陪伴引擎"
            : "已关闭主动提醒引擎（日常对话仍可知晓课表日程）",
          "success"
        );
      } catch (err) {
        e.target.checked = !enable_proactive_reminder;
        showToast(`切换主动引擎状态失败: ${err.message || err}`, "error");
      }
    });
  }

  // 课表中心工具按钮
  document.getElementById("profileSelect").addEventListener("change", (e) => {
    handleSwitchProfile(e.target.value);
  });

  document.getElementById("openProfilesModalBtn").addEventListener("click", () => {
    document.getElementById("newProfileStartDate").value =
      state.config.start_date || "2026-09-07";
    document.getElementById("newProfileTotalWeeks").value = String(
      state.config.total_weeks || 20
    );
    renderProfilesList();
    document.getElementById("profilesModal").style.display = "flex";
  });

  document
    .getElementById("createProfileForm")
    .addEventListener("submit", handleCreateProfileSubmit);

  document.getElementById("openAddCourseModalBtn").addEventListener("click", () => {
    openCourseModal(null);
  });

  document.getElementById("openImportModalBtn").addEventListener("click", () => {
    document.getElementById("importModal").style.display = "flex";
  });

  document.getElementById("openExportModalBtn").addEventListener("click", () => {
    document.getElementById("exportModal").style.display = "flex";
    handleGenerateExportPreview();
  });

  document.getElementById("exportFormatSelect").addEventListener("change", () => {
    handleGenerateExportPreview();
  });

  document.getElementById("exportIncludeEvents").addEventListener("change", () => {
    handleGenerateExportPreview();
  });

  document
    .getElementById("generateExportPreviewBtn")
    .addEventListener("click", handleGenerateExportPreview);
  document
    .getElementById("downloadExportFileBtn")
    .addEventListener("click", handleDownloadExportFile);
  document
    .getElementById("copyExportContentBtn")
    .addEventListener("click", handleCopyExportContent);

  document.getElementById("openConfigModalBtn").addEventListener("click", () => {
    openConfigModal();
  });

  document.getElementById("clearAllCoursesBtn").addEventListener("click", () => {
    handleClearAllCourses("clearAllCoursesBtn");
  });

  // 全部课程筛选与弹窗添加
  document
    .getElementById("addCourseInListBtn")
    .addEventListener("click", () => openCourseModal(null));
  document.getElementById("courseSearchInput").addEventListener("input", renderAllCoursesList);
  document.getElementById("courseDayFilterSelect").addEventListener("change", renderAllCoursesList);

  // 课程弹窗内周次快捷选择按钮
  document.getElementById("weeksAllBtn").addEventListener("click", () => {
    document
      .querySelectorAll("#weekPillsContainer .week-pill")
      .forEach((el) => el.classList.add("selected"));
  });

  document.getElementById("weeksOddBtn").addEventListener("click", () => {
    document.querySelectorAll("#weekPillsContainer .week-pill").forEach((el) => {
      const w = parseInt(el.dataset.week, 10);
      el.classList.toggle("selected", w % 2 === 1);
    });
  });

  document.getElementById("weeksEvenBtn").addEventListener("click", () => {
    document.querySelectorAll("#weekPillsContainer .week-pill").forEach((el) => {
      const w = parseInt(el.dataset.week, 10);
      el.classList.toggle("selected", w % 2 === 0);
    });
  });

  document.getElementById("weeksClearBtn").addEventListener("click", () => {
    document
      .querySelectorAll("#weekPillsContainer .week-pill")
      .forEach((el) => el.classList.remove("selected"));
  });

  // 课程保存、删除与调课
  document.getElementById("courseForm").addEventListener("submit", handleSaveCourse);
  document.getElementById("deleteCourseBtn").addEventListener("click", handleDeleteCourse);
  document.getElementById("rescheduleCourseForm")?.addEventListener("submit", handleRescheduleCourseSubmit);
  document.getElementById("rsStartPeriod")?.addEventListener("change", (e) => {
    const newSp = parseInt(e.target.value, 10) || 1;
    const periodNums = getSortedPeriodNumbers(state.config.period_times);
    const maxP = periodNums[periodNums.length - 1] || 12;
    const span = Math.max(0, Number(state.rsPeriodSpan ?? 1));
    const endSel = document.getElementById("rsEndPeriod");
    if (endSel) endSel.value = String(Math.min(maxP, newSp + span));
    refreshRescheduleConflictBanner();
  });
  document.getElementById("rsEndPeriod")?.addEventListener("change", refreshRescheduleConflictBanner);
  document.getElementById("rsToDate")?.addEventListener("change", refreshRescheduleConflictBanner);
  document.getElementById("openMoveDayModalBtn")?.addEventListener("click", openMoveDayCoursesModal);
  document.getElementById("openCancelDayModalBtn")?.addEventListener("click", () => openCancelDayCoursesModal(formatDateYMD(new Date())));
  document.getElementById("openTodayHolidayBtn")?.addEventListener("click", () => openCancelDayCoursesModal(state.todayDate));
  document.getElementById("cancelDayCoursesForm")?.addEventListener("submit", handleCancelDayCoursesSubmit);
  document.getElementById("cdFromDate")?.addEventListener("change", refreshCancelDayPreview);
  document.getElementById("cdToDate")?.addEventListener("change", refreshCancelDayPreview);
  document.getElementById("cdNote")?.addEventListener("input", refreshCancelDayPreview);
  document.getElementById("dayCourseMetaForm")?.addEventListener("submit", handleDayCourseMetaSubmit);
  document.getElementById("moveDayCoursesForm")?.addEventListener("submit", handleMoveDayCoursesSubmit);
  document.getElementById("mdFromDate")?.addEventListener("change", refreshMoveDayPreview);
  document.getElementById("mdToDate")?.addEventListener("change", refreshMoveDayPreview);
  document.getElementById("mdMode")?.addEventListener("change", refreshMoveDayPreview);

  // 本地文件导入 (.ics / .json)
  const fileInput = document.getElementById("hiddenFileInput");
  const dropzone = document.getElementById("fileDropzone");

  document.getElementById("triggerFileSelectBtn").addEventListener("click", (e) => {
    e.stopPropagation();
    fileInput.value = "";
    fileInput.click();
  });

  dropzone.addEventListener("click", () => {
    fileInput.value = "";
    fileInput.click();
  });

  fileInput.addEventListener("change", (e) => {
    const file = e.target.files?.[0];
    if (file) handleLocalFileSelected(file);
  });

  dropzone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropzone.classList.add("dragover");
  });

  dropzone.addEventListener("dragleave", () => {
    dropzone.classList.remove("dragover");
  });

  dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropzone.classList.remove("dragover");
    const file = e.dataTransfer?.files?.[0];
    if (file) handleLocalFileSelected(file);
  });

  document.getElementById("confirmImportBtn").addEventListener("click", handleConfirmImport);

  // 学期与作息配置弹窗操作
  document.getElementById("addPeriodRowBtn").addEventListener("click", () => {
    syncPeriodsDraftFromInputs();
    const nums = getSortedPeriodNumbers(state.editingPeriodsDraft);
    const nextNum = (nums[nums.length - 1] || 0) + 1;
    state.editingPeriodsDraft[String(nextNum)] = { start: "20:00", end: "20:45" };
    renderPeriodsConfigInputs();
  });

  document.getElementById("removePeriodRowBtn").addEventListener("click", () => {
    syncPeriodsDraftFromInputs();
    const nums = getSortedPeriodNumbers(state.editingPeriodsDraft);
    if (nums.length <= 1) return;
    const lastNum = nums[nums.length - 1];
    delete state.editingPeriodsDraft[String(lastNum)];
    renderPeriodsConfigInputs();
  });

  document.getElementById("configForm").addEventListener("submit", handleSaveConfig);

  // 临时日程与调课表单
  document.getElementById("evtDate").value = formatDateYMD(new Date());

  document.getElementById("evtType").addEventListener("change", (e) => {
    const isCancel = e.target.value === "cancel_course";
    document.getElementById("evtTargetCourseGroup").style.display = isCancel ? "flex" : "none";
    const impRow = document.getElementById("evtImportantRow");
    if (impRow) impRow.style.display = isCancel ? "none" : "flex";
    document.getElementById("evtTitleLabel").textContent = isCancel
      ? "停课课程名称 *"
      : "日程标题 *";
  });

  document.getElementById("evtTargetCourse").addEventListener("change", (e) => {
    const opt = e.target.selectedOptions?.[0];
    if (opt && opt.dataset.name) {
      document.getElementById("evtTitle").value = opt.dataset.name;
      if (opt.dataset.location) {
        document.getElementById("evtLocation").value = opt.dataset.location;
      }
    }
  });

  document.getElementById("quickEventForm").addEventListener("submit", handleQuickEventSubmit);

  document.getElementById("toggleEventSortBtn").addEventListener("click", (e) => {
    state.eventsSortDesc = !state.eventsSortDesc;
    e.currentTarget.textContent = state.eventsSortDesc
      ? "⇅ 排序：按日期倒序"
      : "⇅ 排序：按日期正序";
    renderEventsList();
  });

  document.getElementById("refreshEventsBtn").addEventListener("click", () => {
    loadEvents();
    loadDayOverview();
  });

  // v2.1.0 今日总览、独立备忘与主动陪伴策略事件绑定
  document.getElementById("todayPrevBtn")?.addEventListener("click", () => shiftTodayDate(-1));
  document.getElementById("todayNextBtn")?.addEventListener("click", () => shiftTodayDate(1));
  document.getElementById("todayJumpBtn")?.addEventListener("click", () => {
    state.todayDate = formatDateYMD(new Date());
    loadDayOverview();
  });
  document.getElementById("todayDatePicker")?.addEventListener("change", (e) => {
    if (e.target.value) {
      state.todayDate = e.target.value;
      loadDayOverview();
    }
  });
  document.getElementById("todayQuickScheduleForm")?.addEventListener("submit", handleTodayQuickScheduleSubmit);
  document.getElementById("todayMemoForm")?.addEventListener("submit", (e) => handleMemoAddSubmit(e, "todayMemoInput"));
  document.getElementById("tabMemoForm")?.addEventListener("submit", (e) => handleMemoAddSubmit(e, "tabMemoInput"));
  document.getElementById("todayDailyTaskForm")?.addEventListener("submit", handleTodayDailyTaskSubmit);
  document.getElementById("tabDailyTaskForm")?.addEventListener("submit", handleTabDailyTaskSubmit);

  document.getElementById("todayCompletedToggleBtn")?.addEventListener("click", () => {
    state.todayCompletedExpanded = !state.todayCompletedExpanded;
    const listEl = document.getElementById("todayCompletedList");
    const chevEl = document.getElementById("todayCompletedChevron");
    if (listEl) listEl.style.display = state.todayCompletedExpanded ? "flex" : "none";
    if (chevEl) chevEl.textContent = state.todayCompletedExpanded ? "▾" : "▸";
  });

  document.getElementById("archiveCompletedEventsBtn")?.addEventListener("click", handleArchiveCompletedEvents);
  document.getElementById("openAddDailyTaskModalBtn")?.addEventListener("click", () => openDailyTaskModal(null));
  document.getElementById("dailyTaskModalForm")?.addEventListener("submit", handleDailyTaskModalSubmit);
  document.getElementById("dtModalRepeatType")?.addEventListener("change", syncDailyTaskModalRepeatUI);
  document.querySelectorAll(".dt-wd-pill").forEach((pill) => {
    pill.addEventListener("click", () => pill.classList.toggle("selected"));
  });
  document.getElementById("trashRetentionSelect")?.addEventListener("change", handleTrashRetentionChange);
  document.getElementById("emptyTrashBtn")?.addEventListener("click", handleEmptyTrash);

  document.querySelectorAll(".evt-filter-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.eventFilter = btn.dataset.filter || "all";
      document.querySelectorAll(".evt-filter-btn").forEach((b) => {
        b.classList.remove("btn-primary");
        b.classList.add("btn-outline");
      });
      btn.classList.remove("btn-outline");
      btn.classList.add("btn-primary");
      renderEventsList();
    });
  });

  document.getElementById("proactiveSettingsForm")?.addEventListener("submit", handleSaveProactiveSettings);
  document.getElementById("saveSettingsTopBtn")?.addEventListener("click", () => {
    const form = document.getElementById("proactiveSettingsForm");
    if (form && typeof form.requestSubmit === "function") {
      form.requestSubmit();
    } else if (form) {
      form.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
    }
  });
  document.getElementById("proactiveSettingsForm")?.addEventListener("input", syncSettingsDirtyState);
  document.getElementById("proactiveSettingsForm")?.addEventListener("change", syncSettingsDirtyState);
  document.getElementById("revertSettingsBtn")?.addEventListener("click", () => {
    state.clearJevKeyPending = false;
    renderProactiveTab();
    showToast("已还原为已保存的设置", "info");
  });

  document.querySelectorAll(".set-subtab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const subId = btn.dataset.setSubtab;
      document.querySelectorAll(".set-subtab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".set-subpanel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(subId)?.classList.add("active");
    });
  });

  document.getElementById("presetQuietNightBtn")?.addEventListener("click", () => {
    const inp = document.getElementById("psQuietHours");
    if (inp) {
      inp.value = "00:00-07:30";
      syncSettingsDirtyState();
    }
  });
  document.getElementById("presetQuietNapBtn")?.addEventListener("click", () => {
    const inp = document.getElementById("psQuietHours");
    if (inp) {
      inp.value = "00:30-08:00, 12:30-14:00";
      syncSettingsDirtyState();
    }
  });
  document.getElementById("refreshLogsBtn")?.addEventListener("click", async () => {
    await loadOverview(true);
    showToast("已刷新评估记录", "success");
  });
  document.querySelectorAll(".log-filter-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.logFilter = btn.dataset.logFilter || "all";
      state.logPage = 1;
      document.querySelectorAll(".log-filter-btn").forEach((b) => {
        b.classList.remove("btn-primary");
        b.classList.add("btn-outline");
      });
      btn.classList.remove("btn-outline");
      btn.classList.add("btn-primary");
      renderJevLogs();
    });
  });
  document.getElementById("jevLogPageSizeSelect")?.addEventListener("change", (ev) => {
    state.logPageSize = Math.max(1, parseInt(ev.target.value || "10", 10) || 10);
    state.logPage = 1;
    renderJevLogs();
  });
  const jumpLogPage = (getNextPage) => {
    state.logPage = getNextPage();
    renderJevLogs();
    document.getElementById("jevLogsContainer")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };
  document.getElementById("jevLogsFirstBtn")?.addEventListener("click", () => jumpLogPage(() => 1));
  document.getElementById("jevLogsPrevBtn")?.addEventListener("click", () => jumpLogPage(() => Math.max(1, state.logPage - 1)));
  document.getElementById("jevLogsNextBtn")?.addEventListener("click", () => jumpLogPage(() => state.logPage + 1));
  document.getElementById("jevLogsLastBtn")?.addEventListener("click", () => jumpLogPage(() => 999999));
  document.getElementById("clearSkipLogsBtn")?.addEventListener("click", handleClearSkipLogs);
  document.getElementById("clearTestLogsBtn")?.addEventListener("click", handleClearTestLogs);
  document.getElementById("clearAllLogsBtn")?.addEventListener("click", handleClearAllLogs);

  document.getElementById("rescanJudgeBtn")?.addEventListener("click", handleRescanJudgeSources);
  document.getElementById("refreshHealthStatusBtn")?.addEventListener("click", handleRefreshHealthStatus);
  document.getElementById("resetHealthFingerprintsBtn")?.addEventListener("click", handleResetHealthFingerprints);
  document.getElementById("clearJevKeyBtn")?.addEventListener("click", handleClearJevKey);
  document.getElementById("pinSessionBtn")?.addEventListener("click", () => handlePinSession(true));
  document.getElementById("unpinSessionBtn")?.addEventListener("click", () => handlePinSession(false));
  document.getElementById("psJevProviderSelect")?.addEventListener("change", (ev) => {
    const manualDetails = document.getElementById("manualEndpointDetails");
    if (manualDetails && ev.target?.value === "manual") {
      manualDetails.open = true;
    }
  });
  document.getElementById("testJudgeBtn")?.addEventListener("click", handleTestJudge);
  document.getElementById("testWakeupBtn")?.addEventListener("click", handleTestWakeup);
  document.getElementById("editEventForm")?.addEventListener("submit", handleEditEventSubmit);
  document.getElementById("exportFullBackupBtn")?.addEventListener("click", handleExportFullBackup);
  document.getElementById("importFullBackupBtn")?.addEventListener("click", () => {
    const inp = document.getElementById("fullBackupFileInput");
    if (inp) {
      inp.value = "";
      inp.click();
    }
  });
  document.getElementById("fullBackupFileInput")?.addEventListener("change", (ev) => {
    const f = ev.target.files?.[0];
    if (f) handleImportFullBackupFile(f);
  });
}

// ==================== v2.1.0 今日总览、独立开关、备忘与策略控制 ====================

async function loadDayOverview() {
  try {
    const res = await callBridgeApi("day", "POST", { date: state.todayDate });
    const payload = res?.data && res.data.day_overview ? res.data : res;
    if (payload && payload.day_overview) {
      state.dayOverview = payload.day_overview;
      renderTodayView();
      renderDailyTasksLists();
    }
  } catch (err) {
    console.error("加载当日时间轴失败:", err);
    showToast(`切换日期失败: ${err.message || err}`, "error");
  }
}

function shiftTodayDate(deltaDays) {
  const dt = parseDateYMD(state.todayDate);
  dt.setDate(dt.getDate() + deltaDays);
  state.todayDate = formatDateYMD(dt);
  loadDayOverview();
}

async function saveModuleToggleSetting(settingKey, enabled, label) {
  try {
    const res = await callBridgeApi("proactive/settings", "POST", {
      action: "save",
      [settingKey]: Boolean(enabled),
    });
    const data = res?.data || res;
    if (data?.settings) state.settings = { ...state.settings, ...data.settings };
    renderTopbar();
    renderTodayView();
    renderProactiveTab();
    showToast(`${label}已${enabled ? "开启" : "关闭"}`, "success");
  } catch (err) {
    await loadOverview(true);
    showToast(`切换${label}失败: ${err.message || err}`, "error");
  }
}

async function handleToggleMuteDay() {
  const curMuted = Boolean(state.dayOverview?.is_muted_day);
  try {
    const res = await callBridgeApi("day/mute", "POST", {
      date: state.todayDate,
      muted: !curMuted,
    });
    const data = res?.data || res;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderTodayView();
    showToast(data.message || (!curMuted ? "已静音当日全部闹钟" : "已恢复当日闹钟"), "success");
  } catch (err) {
    showToast(`操作失败: ${err.message || err}`, "error");
  }
}

function syncAdvanceStatsFromPayload(data) {
  if (data && data.advance_sync) {
    state.advanceSync = data.advance_sync;
  }
  renderAdvanceSyncStatus();
}

function renderAdvanceSyncStatus() {
  const courseStatusEl = document.getElementById("courseAdvSyncStatus");
  const courseResetBtn = document.getElementById("resetAllCourseAdvBtn");
  const schedStatusEl = document.getElementById("schedAdvSyncStatus");
  const schedResetBtn = document.getElementById("resetAllSchedAdvBtn");

  let courseUnfollowed = 0;
  let schedUnfollowed = 0;
  if (state.advanceSync && typeof state.advanceSync.course_unfollowed_count === "number") {
    courseUnfollowed = state.advanceSync.course_unfollowed_count;
    schedUnfollowed = Number(state.advanceSync.custom_schedule_count || 0);
  } else {
    const customCourses = (state.courses || []).filter((c) => Boolean(c.custom_advance)).length;
    const todayOverrides = (state.dayOverview?.timeline || []).filter(
      (item) => item.kind === "course" && Boolean(item.day_override_has_advance)
    ).length;
    courseUnfollowed = customCourses + todayOverrides;
    schedUnfollowed = (state.events || []).filter(
      (e) => e.type === "custom_event" && Boolean(e.custom_advance)
    ).length;
  }

  if (courseStatusEl) {
    courseStatusEl.textContent = courseUnfollowed === 0 ? "✓ 全部已跟随" : `有 ${courseUnfollowed} 项未跟随`;
    courseStatusEl.className = `adv-sync-status ${courseUnfollowed === 0 ? "is-synced" : "is-pending"}`;
  }
  if (courseResetBtn) {
    courseResetBtn.style.display = courseUnfollowed === 0 ? "none" : "inline-flex";
  }

  if (schedStatusEl) {
    schedStatusEl.textContent = schedUnfollowed === 0 ? "✓ 全部已跟随" : `有 ${schedUnfollowed} 项未跟随`;
    schedStatusEl.className = `adv-sync-status ${schedUnfollowed === 0 ? "is-synced" : "is-pending"}`;
  }
  if (schedResetBtn) {
    schedResetBtn.style.display = schedUnfollowed === 0 ? "none" : "inline-flex";
  }
}

async function clearDayCourseOverride(courseId) {
  try {
    const res = await callBridgeApi("course/toggle", "POST", {
      id: courseId,
      scope: "day",
      date: state.todayDate,
      clear_override: true,
    });
    const data = res?.data || res;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderTodayView();
    showToast(data.message || "已撤回今日临时修改，恢复跟随课表", "success");
  } catch (err) {
    showToast(`撤回失败: ${err.message || err}`, "error");
  }
}

async function toggleCourseEarlyEnd(courseId, earlyEnd) {
  try {
    const payload = {
      id: courseId,
      scope: "day",
      date: state.todayDate,
    };
    if (earlyEnd) {
      payload.early_end = true;
    } else {
      payload.clear_early_end = true;
    }
    const res = await callBridgeApi("course/toggle", "POST", payload);
    const data = res?.data || res;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderTodayView();
    showToast(
      data.message || (earlyEnd ? "已标记提前下课" : "已撤销提前下课标记"),
      "success"
    );
  } catch (err) {
    showToast(`${earlyEnd ? "标记提前下课" : "撤销提前下课"}失败: ${err.message || err}`, "error");
  }
}

async function clearDayScheduleOverride(eventId) {
  try {
    const res = await callBridgeApi("schedule/toggle", "POST", {
      id: eventId,
      scope: "day",
      date: state.todayDate,
      clear_override: true,
    });
    const data = res?.data || res;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderTodayView();
    showToast(data.message || "已撤回今日临时修改，恢复跟随总开关", "success");
  } catch (err) {
    showToast(`撤回失败: ${err.message || err}`, "error");
  }
}

async function toggleDayScheduleRemind(eventId, patch = {}) {
  const bodyPatch = typeof patch === "boolean" ? { remind: patch } : { ...(patch || {}) };
  try {
    const res = await callBridgeApi("schedule/toggle", "POST", {
      id: eventId,
      scope: "day",
      date: state.todayDate,
      ...bodyPatch,
    });
    const data = res?.data || res;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderTodayView();
    showToast(data.message || "已仅更新今日日程安排", "success");
  } catch (err) {
    showToast(`更新日程失败: ${err.message || err}`, "error");
    await loadDayOverview();
  }
}

async function toggleDayDailyTask(taskId, patch = {}) {
  try {
    const res = await callBridgeApi("daily_tasks", "POST", {
      id: taskId,
      scope: "day",
      date: state.todayDate,
      ...(patch || {}),
    });
    const data = res?.data || res;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderDailyTasksLists();
    renderTodayView();
    showToast(data.message || "已仅更新今日周期任务设置", "success");
  } catch (err) {
    showToast(`更新今日任务失败: ${err.message || err}`, "error");
    await loadDayOverview();
  }
}

async function clearDayDailyTaskOverride(taskId) {
  try {
    const res = await callBridgeApi("daily_tasks", "POST", {
      id: taskId,
      scope: "day",
      date: state.todayDate,
      clear_override: true,
    });
    const data = res?.data || res;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderDailyTasksLists();
    renderTodayView();
    showToast(data.message || "已撤回今日临时修改，恢复跟随任务模板", "success");
  } catch (err) {
    showToast(`撤回失败: ${err.message || err}`, "error");
  }
}

async function resetCourseAdvanceToDefault(courseId) {
  try {
    const res = await callBridgeApi("course/toggle", "POST", {
      id: courseId,
      scope: "course",
      reset_advance: true,
    });
    const data = res?.data || res;
    if (Array.isArray(data.courses)) state.courses = data.courses;
    if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderScheduleGrid();
    renderAllCoursesList();
    renderTodayView();
    showToast(data.message || "已恢复跟随全局默认提前时间", "success");
  } catch (err) {
    showToast(`恢复失败: ${err.message || err}`, "error");
  }
}

async function handleBatchResetSchedulesAdvance() {
  try {
    const res = await callBridgeApi("schedule/toggle", "POST", {
      scope: "all_schedules",
      reset_advance: true,
    });
    const data = res?.data || res;
    if (Array.isArray(data.events)) state.events = data.events;
    if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderEventsList();
    renderTodayView();
    showToast(data.message || "已重置全部日程跟随全局默认", "success");
  } catch (err) {
    showToast(`重置失败: ${err.message || err}`, "error");
  }
}

async function handleBatchCourseRemind(patch) {
  try {
    const res = await callBridgeApi("course/toggle", "POST", {
      scope: "all_courses",
      date: state.todayDate,
      ...patch,
    });
    const data = res?.data || res;
    if (Array.isArray(data.courses)) state.courses = data.courses;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderScheduleGrid();
    renderAllCoursesList();
    renderTodayView();
    closeModal("batchCourseRemindModal");
    showToast(data.message || "已批量更新全部课程提醒", "success");
  } catch (err) {
    showToast(`批量更新失败: ${err.message || err}`, "error");
  }
}

async function toggleCourseRemind(courseId, remind, advanceMin, scope = "course") {
  const payload = { id: courseId, scope };
  if (scope === "day") payload.date = state.todayDate;
  if (remind !== null && remind !== undefined) payload.remind = Boolean(remind);
  if (advanceMin !== null && advanceMin !== undefined) payload.advance_min = Number(advanceMin);
  try {
    const res = await callBridgeApi("course/toggle", "POST", payload);
    const data = res?.data || res;
    if (Array.isArray(data.courses)) state.courses = data.courses;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    if (scope !== "day") {
      renderScheduleGrid();
      renderAllCoursesList();
    }
    renderTodayView();
    showToast(
      scope === "day"
        ? data.message || `已仅更新 ${state.todayDate} 这节课提醒（不影响下周课表）`
        : "已更新课表长期默认提醒",
      "success"
    );
  } catch (err) {
    showToast(`更新课程提醒失败: ${err.message || err}`, "error");
    await loadOverview(true);
  }
}

async function toggleScheduleItem(eventId, patch) {
  try {
    const res = await callBridgeApi("schedule/toggle", "POST", { id: eventId, ...patch });
    const data = res?.data || res;
    if (Array.isArray(data.events)) state.events = data.events;
    if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    syncAdvanceStatsFromPayload(data);
    renderEventsList();
    renderTodayView();
    showToast("日程状态已更新", "success");
  } catch (err) {
    showToast(`更新日程失败: ${err.message || err}`, "error");
  }
}

async function handleTodayQuickScheduleSubmit(e) {
  e.preventDefault();
  const title = document.getElementById("tqsTitle").value.trim();
  const start_time = document.getElementById("tqsStartTime").value.trim();
  const end_time = document.getElementById("tqsEndTime").value.trim();
  const location = document.getElementById("tqsLocation").value.trim();
  const note = document.getElementById("tqsNote").value.trim();
  const remind = document.getElementById("tqsRemind").checked;
  const advance_min = parseAdvanceMinutes(
    document.getElementById("tqsAdvance").value,
    state.settings?.default_schedule_advance_min ?? 30
  );
  const is_important = Boolean(document.getElementById("tqsImportant")?.checked);
  const remind_days_before = Math.max(0, Math.min(30, parseInt(document.getElementById("tqsRemindDays")?.value || "0", 10) || 0));
  if (!title) return showToast("请填写日程内容", "error");

  try {
    await callBridgeApi("events/save", "POST", {
      action: "save",
      event: {
        date: state.todayDate,
        type: "custom_event",
        title,
        start_time,
        end_time,
        location,
        note,
        remind,
        advance_min,
        is_important,
        remind_days_before,
      },
    });
    document.getElementById("tqsTitle").value = "";
    document.getElementById("tqsLocation").value = "";
    document.getElementById("tqsNote").value = "";
    if (document.getElementById("tqsImportant")) document.getElementById("tqsImportant").checked = false;
    if (document.getElementById("tqsRemindDays")) document.getElementById("tqsRemindDays").value = "0";
    closeModal("quickScheduleModal");
    showToast("已记入当日日程", "success");
    await Promise.all([loadEvents(), loadDayOverview()]);
  } catch (err) {
    showToast(`添加日程失败: ${err.message || err}`, "error");
  }
}

function buildTaskChecklistHtml(taskId, checklist, doneIndices) {
  if (!Array.isArray(checklist) || !checklist.length) return "";
  const doneSet = new Set(Array.isArray(doneIndices) ? doneIndices : []);
  return `<div class="task-checklist">${checklist
    .map((step, idx) => {
      const checked = doneSet.has(idx);
      return `<label class="task-checklist-item ${checked ? "is-checked" : ""}">
        <input type="checkbox" class="task-ck-box" data-task-id="${escapeHtml(taskId)}" data-index="${idx}" ${
        checked ? "checked" : ""
      } />
        <span>${escapeHtml(step)}</span>
      </label>`;
    })
    .join("")}</div>`;
}

function attachChecklistHandlers(containerEl, taskId) {
  containerEl.querySelectorAll(".task-ck-box").forEach((box) => {
    box.addEventListener("change", (ev) => {
      const idx = parseInt(ev.target.dataset.index || "0", 10);
      handleDailyTaskOp("toggle_checklist", taskId, {
        index: idx,
        checked: ev.target.checked,
        date: state.todayDate,
      });
    });
  });
}

function renderTodayCompletedList(completedItems) {
  const secEl = document.getElementById("todayCompletedSection");
  const countEl = document.getElementById("todayCompletedCount");
  const listEl = document.getElementById("todayCompletedList");
  const chevEl = document.getElementById("todayCompletedChevron");
  if (!secEl || !listEl || !countEl) return;

  const items = Array.isArray(completedItems) ? completedItems : [];
  countEl.textContent = String(items.length);
  if (!items.length) {
    secEl.style.display = "none";
    listEl.innerHTML = "";
    return;
  }

  secEl.style.display = "block";
  listEl.style.display = state.todayCompletedExpanded ? "flex" : "none";
  if (chevEl) chevEl.textContent = state.todayCompletedExpanded ? "▾" : "▸";
  listEl.innerHTML = "";

  for (const item of items) {
    const kind = item.kind;
    const tagTxt =
      kind === "course"
        ? item.is_rescheduled
          ? "🔄 调入课程"
          : "📚 固定课程"
        : kind === "daily_task"
        ? "🔁 周期任务"
        : kind === "memo"
        ? "📝 备忘"
        : "📌 单次日程";
    const statusTxt =
      kind === "course"
        ? item.early_ended
          ? item.ended_at
            ? `${item.ended_at} 提前下课`
            : "已提前下课"
          : "已结束"
        : item.status_label || "已完成";
    const timePart =
      item.start_time && item.start_time !== "00:00"
        ? item.end_time
          ? `${item.start_time}-${item.end_time}`
          : item.start_time
        : kind === "memo"
        ? "今日完成"
        : "全天";
    const row = document.createElement("div");
    row.className = "timeline-row is-muted-done";
    row.innerHTML = `
      <div class="timeline-left">
        <div class="timeline-clock">
          <span>${escapeHtml(timePart)}</span>
          <span class="timeline-clock-sub">${escapeHtml(statusTxt)}</span>
        </div>
        <div class="event-info-main">
          <div class="event-title-line">
            <span class="event-type-tag">${tagTxt}</span>
            <span class="event-title-text">${escapeHtml(item.title)}</span>
            <span class="phase-badge ended">${escapeHtml(statusTxt)}</span>
            ${item.repeat_label ? `<span class="repeat-cycle-badge">${escapeHtml(item.repeat_label)}</span>` : ""}
          </div>
          ${item.location || item.note ? `<div class="event-meta-line">${item.location ? `<span>📍 ${escapeHtml(item.location)}</span>` : ""}${item.note ? `<span>💬 ${escapeHtml(item.note)}</span>` : ""}</div>` : ""}
        </div>
      </div>
      <div class="timeline-controls">
        ${
          kind === "course"
            ? item.early_ended
              ? `<button type="button" class="btn btn-outline btn-xs completed-undo-btn" title="撤销提前下课标记，恢复按课表时间判定">↩️ 撤销</button>`
              : `<span class="slot-meta-text">已下课</span>`
            : kind === "custom_event" && !item.done
            ? `<button type="button" class="btn btn-outline btn-xs completed-done-btn">✓ 确认完成</button>`
            : `<button type="button" class="btn btn-outline btn-xs completed-undo-btn">↩️ 撤销</button>`
        }
        ${
          kind === "custom_event" || kind === "memo"
            ? `<button type="button" class="btn btn-ghost btn-xs completed-trash-btn" title="移入回收站">🗑️ 回收站</button>`
            : ""
        }
      </div>
    `;

    row.querySelector(".completed-done-btn")?.addEventListener("click", () => {
      toggleScheduleItem(item.id, { done: true });
    });
    row.querySelector(".completed-undo-btn")?.addEventListener("click", () => {
      if (kind === "course") {
        toggleCourseEarlyEnd(item.id, false);
      } else if (kind === "daily_task") {
        handleDailyTaskOp("toggle_done", item.id, { done: false, date: state.todayDate });
      } else if (kind === "memo") {
        handleMemoOp("toggle", item.id, false);
      } else {
        toggleScheduleItem(item.id, { done: false });
      }
    });

    row.querySelector(".completed-trash-btn")?.addEventListener("click", async () => {
      if (kind === "memo") {
        await handleMemoOp("delete", item.id);
      } else {
        try {
          const res = await callBridgeApi("events/save", "POST", { action: "delete", event: { id: item.id } });
          const data = res?.data || res;
          if (Array.isArray(data?.trash)) state.trash = data.trash;
          renderTrashList();
          showToast(`已移入回收站：${item.title}`, "success");
          await Promise.all([loadEvents(), loadDayOverview()]);
        } catch (err) {
          showToast(`移入回收站失败: ${err.message || err}`, "error");
        }
      }
    });

    listEl.appendChild(row);
  }
}

function renderTodayView() {
  const picker = document.getElementById("todayDatePicker");
  if (picker) picker.value = state.todayDate;

  const ov = state.dayOverview;
  const timelineEl = document.getElementById("todayTimelineContainer");
  const counterEl = document.getElementById("todayCounter");
  const metaBadgeEl = document.getElementById("todayMetaBadge");
  const statsRowEl = document.getElementById("todayStatsRow");
  const bannerEl = document.getElementById("todayBannerPreview");

  if (!ov || !timelineEl) return;

  const isMutedDay = Boolean(ov.is_muted_day);
  const muteBtn = document.getElementById("toggleMuteDayBtn");
  const mutedNotice = document.getElementById("todayMutedNotice");
  if (muteBtn) {
    muteBtn.textContent = isMutedDay ? "🔔 恢复今日提醒" : "🔕 今日全部静音";
    muteBtn.classList.toggle("btn-danger", isMutedDay);
    muteBtn.classList.toggle("btn-outline", !isMutedDay);
  }
  if (mutedNotice) {
    mutedNotice.style.display = isMutedDay ? "block" : "none";
  }

  const items = Array.isArray(ov.active_timeline)
    ? ov.active_timeline
    : Array.isArray(ov.timeline)
    ? ov.timeline
    : [];
  const completedItems = Array.isArray(ov.completed_items) ? ov.completed_items : [];
  renderTodayCompletedList(completedItems);

  if (counterEl) {
    const activeCnt = items.filter((x) => x.status !== "cancelled").length;
    counterEl.textContent = String(activeCnt);
  }
  if (metaBadgeEl) {
    const dayTag = ov.is_today ? "今天 · " : "";
    metaBadgeEl.textContent = `${dayTag}${ov.weekday} · 第 ${ov.week_num} 教学周`;
  }
  if (statsRowEl && ov.stats) {
    statsRowEl.innerHTML = `
      <span class="stat-chip">📚 课程 ${ov.stats.course_count} 节</span>
      <span class="stat-chip">📌 日程 ${ov.stats.schedule_count} 项</span>
      <span class="stat-chip">🔁 周期 ${ov.stats.daily_done_count ?? 0}/${ov.stats.daily_total_count ?? 0}</span>
      <span class="stat-chip">🔔 必达闹钟 ${ov.stats.alarm_on_count} 项</span>
      <span class="stat-chip">📝 备忘 ${ov.stats.unfinished_memo_count} 条</span>
    `;
  }
  if (bannerEl) {
    bannerEl.textContent = ov.context_banner || "（切换到今天可预览实时状态看板）";
  }

  const cdStripEl = document.getElementById("todayCountdownStrip");
  if (cdStripEl) {
    const cdList = (Array.isArray(ov.countdown_items) ? ov.countdown_items : []).filter((c) => Number(c.days_left) >= 0);
    if (cdList.length) {
      cdStripEl.style.display = "flex";
      cdStripEl.innerHTML = `<span class="muted-subtip" style="font-weight:600;">⏳ 重要日程/DDL 倒计时：</span>`;
      for (const cd of cdList.slice(0, 6)) {
        const dLeft = Number(cd.days_left);
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = `countdown-chip ${dLeft <= 2 ? "is-urgent" : ""}`;
        chip.title = `${cd.date} · 点击编辑日程`;
        chip.textContent = `⭐ ${cd.title}（${dLeft === 0 ? "今天" : `剩${dLeft}天`}）`;
        chip.addEventListener("click", () => {
          const matchedEvt = (state.events || []).find((ev) => ev.id === cd.id);
          if (matchedEvt) openEditEventModal(matchedEvt);
        });
        cdStripEl.appendChild(chip);
      }
    } else {
      cdStripEl.style.display = "none";
      cdStripEl.innerHTML = "";
    }
  }

  if (!items.length) {
    timelineEl.classList.remove("timeline-track-list");
    timelineEl.innerHTML = `<div class="empty-state">${
      completedItems.length
        ? "今日待办日程与课程已全部完成，可在下方展开「今日已完成清单」查看！"
        : "当天暂无固定课程、日程或定时周期任务。可在上方快速记一条，或在聊天中直接跟 AI 说！"
    }</div>`;
    renderDailyTasksLists();
    return;
  }

  timelineEl.classList.add("timeline-track-list");
  timelineEl.innerHTML = "";
  for (const item of items) {
    const isCourse = item.kind === "course";
    const isDaily = item.kind === "daily_task";
    const isCancelled = item.status === "cancelled";
    const isDone = Boolean(item.done);
    const timeMain =
      item.start_time && item.start_time !== "00:00"
        ? item.end_time
          ? `${item.start_time}-${item.end_time}`
          : item.start_time
        : "全天";
    const subClock = isCourse
      ? item.start_period > 0
        ? `第${item.start_period}-${item.end_period}节`
        : "调入课程"
      : isDaily
      ? `${item.repeat_label || "每天"} · 🔥${item.streak || 0}`
      : "单次日程";
    const typeTagHtml = isCourse ? (item.is_rescheduled ? "🔄 调课" : "📚 课程") : isDaily ? "🔁 周期" : "📌 日程";
    const locTxt = item.location ? `📍 ${escapeHtml(item.location)}` : "";
    const teacherTxt = item.teacher ? `👤 ${escapeHtml(item.teacher)}` : "";
    const noteTxt = item.note ? `💬 ${escapeHtml(item.note)}` : "";

    const row = document.createElement("div");
    const kindCls = isCourse ? "is-kind-course" : isDaily ? "is-kind-daily" : "is-kind-schedule";
    const itemAccent =
      isDone || isCancelled
        ? "#94a3b8"
        : isCourse
        ? item.color || "#5b5bd6"
        : isDaily
        ? "#10b981"
        : "#5b5bd6";
    row.style.setProperty("--item-accent", itemAccent);
    row.className = `timeline-row ${kindCls} ${item.status === "ongoing" ? "is-ongoing" : ""} ${
      isDone || isCancelled ? "is-muted-done" : ""
    }`;

    const courseModOn = state.settings?.enable_course_reminders !== false;
    const schedModOn = state.settings?.enable_schedule_reminders !== false;
    const dailyModOn = state.settings?.enable_daily_task_reminders !== false;
    const isModuleOff =
      (isCourse && !courseModOn) || (!isCourse && !isDaily && !schedModOn) || (isDaily && !dailyModOn);
    const effectiveRemind =
      typeof item.effective_remind === "boolean" ? item.effective_remind : Boolean(item.remind) && !isModuleOff;
    const showModuleOffBadge = isModuleOff && !item.bypass_module_off;

    const overrideParts = [];
    if (item.bypass_module_off) {
      overrideParts.push("单独开启（不受模块总开关关闭影响）");
    } else {
      if (item.day_override_has_remind) overrideParts.push("开关");
      if (item.day_override_has_advance) overrideParts.push("提前时间");
      if (item.day_override_has_time) overrideParts.push("今日时间");
      if (item.day_override_has_location) overrideParts.push("教室");
      if (item.day_override_has_note) overrideParts.push("备注");
    }
    const overrideDetail = overrideParts.length ? `仅今日修改了${overrideParts.join("、")}` : "仅今日临时修改";
    const overrideTitle = item.bypass_module_off
      ? `已仅今日单独开启（不受模块总开关关闭影响），点击撤回今日临时修改并恢复跟随总开关`
      : `${overrideDetail}（不影响长期模板），点击撤回今日临时修改`;

    const switchTitle = item.bypass_module_off
      ? "已仅今日单独开启（不受模块总开关关闭影响）"
      : showModuleOffBadge
      ? "该分类总开关已关闭（拨开可仅今日单独开启，不影响总开关）"
      : effectiveRemind
      ? "仅切换今天这项提醒（不影响长期模板）"
      : "仅今天已静音（不影响长期模板）";

    const descHtml = item.description
      ? `<div class="task-desc-block">${escapeHtml(item.description)}</div>`
      : "";
    const ckHtml = isDaily
      ? buildTaskChecklistHtml(item.id, item.checklist, item.checklist_done_indices)
      : "";

    row.innerHTML = `
      <span class="timeline-node" aria-hidden="true"></span>
      <div class="timeline-left">
        <div class="timeline-clock">
          <span>${escapeHtml(timeMain)}</span>
          <span class="timeline-clock-sub">${escapeHtml(subClock)}</span>
        </div>
        <div class="event-info-main">
          <div class="event-title-line">
            <span class="event-type-tag ${isCourse ? "custom" : ""}">${typeTagHtml}</span>
            <span class="event-title-text">${escapeHtml(item.title)}</span>
            ${
              item.status_label
                ? `<span class="phase-badge ${escapeHtml(item.status || "")}">${escapeHtml(item.status_label)}</span>`
                : ""
            }
            ${
              item.is_day_override
                ? `<button type="button" class="day-override-badge day-override-btn" title="${escapeHtml(
                    overrideTitle
                  )}">仅今日 ×</button>`
                : ""
            }
            ${!item.is_day_override && item.custom_advance ? `<span class="custom-adv-badge" title="该项单独定制了提前分钟">自定义</span>` : ""}
            ${showModuleOffBadge ? `<span class="module-off-badge" title="该分类总开关已关闭，拨开右侧开关可仅今日单独开启">模块已关</span>` : ""}
          </div>
          <div class="event-meta-line">
            ${locTxt ? `<span>${locTxt}</span>` : ""}
            ${teacherTxt ? `<span>${teacherTxt}</span>` : ""}
            ${noteTxt ? `<span>${noteTxt}</span>` : ""}
          </div>
          ${descHtml}
          ${ckHtml}
        </div>
      </div>
      <div class="timeline-controls">
        ${
          !isCancelled
            ? `
          ${
            isDaily
              ? `<input type="time" class="form-input tl-time-input" value="${escapeHtml(
                  item.start_time || ""
                )}" title="仅今日临时调整时间（不影响模板）" />`
              : ""
          }
          <div class="adv-custom-wrap" title="仅今日自定义提前提醒分钟（0=准点，0~180）">
            <span>提前</span>
            <input type="number" class="form-input adv-min-input tl-adv-input" min="0" max="180" value="${
              item.advance_min !== undefined && item.advance_min !== null ? Number(item.advance_min) : 30
            }" list="advMinPresets" />
            <span>分</span>
          </div>
          <label class="switch-pill" title="${escapeHtml(switchTitle)}">
            <input type="checkbox" class="tl-remind-switch" ${effectiveRemind ? "checked" : ""} />
            <span class="slider"></span>
          </label>
          ${
            !isCourse
              ? `<button type="button" class="btn btn-outline btn-xs tl-done-btn">${isDone ? "恢复" : isDaily ? "✓ 打卡" : "✓ 完成"}</button>`
              : `
                <button type="button" class="btn btn-ghost btn-xs tl-course-meta-btn" title="仅今日临时修改教室或添加备注（不影响课表模板）">📍 改教室/备注</button>
                <button type="button" class="btn btn-ghost btn-xs tl-course-cancel-btn" title="仅今天这节课请假或停课，不影响下周">🚫 请假</button>
                ${
                  ov.is_today
                    ? `<button type="button" class="btn btn-outline btn-xs tl-early-end-btn" title="仅今日标记这节课提前结束（立刻归入已完成清单并同步给 AI，不影响固定课表）">${
                        item.status === "ongoing" ? "✓ 提前下课" : "✓ 提前结束"
                      }</button>`
                    : ""
                }
              `
          }
        `
            : `<span class="slot-meta-text">${escapeHtml(
                (() => {
                  const lbl = String(item.status_label || "已停课").trim();
                  const nt = String(item.note || "").trim();
                  if (!nt || nt === lbl || (lbl === "已请假" && nt === "请假") || (lbl === "已停课" && nt === "临时停课")) {
                    return lbl;
                  }
                  return `${lbl} · ${nt}`;
                })()
              )}</span>${
                item.cancel_event_id
                  ? `<button type="button" class="btn btn-outline btn-xs tl-restore-cancel-btn" title="恢复当天这节课正常上课">↩️ 恢复</button>`
                  : ""
              }`
        }
      </div>
    `;

    if (!isCancelled) {
      if (isDaily) {
        attachChecklistHandlers(row, item.id);
      }
      row.querySelector(".day-override-btn")?.addEventListener("click", () => {
        if (isCourse) {
          clearDayCourseOverride(item.id);
        } else if (isDaily) {
          clearDayDailyTaskOverride(item.id);
        } else {
          clearDayScheduleOverride(item.id);
        }
      });
      row.querySelector(".tl-time-input")?.addEventListener("change", (ev) => {
        const val = ev.target.value.trim();
        if (val) {
          toggleDayDailyTask(item.id, { time: val });
        }
      });
      row.querySelector(".tl-remind-switch").addEventListener("change", (ev) => {
        if (isCourse) {
          toggleCourseRemind(item.id, ev.target.checked, null, "day");
        } else if (isDaily) {
          toggleDayDailyTask(item.id, { remind: ev.target.checked });
        } else {
          toggleDayScheduleRemind(item.id, { remind: ev.target.checked });
        }
      });
      row.querySelector(".tl-adv-input").addEventListener("change", (ev) => {
        const val = parseAdvanceMinutes(ev.target.value, 30);
        ev.target.value = String(val);
        if (isCourse) {
          toggleCourseRemind(item.id, null, val, "day");
        } else if (isDaily) {
          toggleDayDailyTask(item.id, { advance_min: val });
        } else {
          toggleDayScheduleRemind(item.id, { advance_min: val });
        }
      });
      if (!isCourse) {
        row.querySelector(".tl-done-btn").addEventListener("click", () => {
          if (isDaily) {
            handleDailyTaskOp("toggle_done", item.id, { done: !isDone, date: state.todayDate });
          } else {
            toggleScheduleItem(item.id, { done: !isDone });
          }
        });
      } else {
        row.querySelector(".tl-course-meta-btn")?.addEventListener("click", () => {
          openDayCourseMetaModal(item);
        });
        row.querySelector(".tl-course-cancel-btn")?.addEventListener("click", () => {
          handleCancelSingleCourse(item.id, item.title, state.todayDate, "请假");
        });
        row.querySelector(".tl-early-end-btn")?.addEventListener("click", () => {
          toggleCourseEarlyEnd(item.id, true);
        });
      }
    } else {
      row.querySelector(".tl-restore-cancel-btn")?.addEventListener("click", () => {
        if (item.cancel_event_id) {
          handleRestoreCancelledCourse(item.cancel_event_id, item.title);
        }
      });
    }

    timelineEl.appendChild(row);
  }
  renderDailyTasksLists();
}

async function handleMemoAddSubmit(e, inputId) {
  e.preventDefault();
  const input = document.getElementById(inputId);
  const content = input.value.trim();
  if (!content) return;
  try {
    const res = await callBridgeApi("memos", "POST", { action: "add", content });
    const data = res?.data || res;
    if (Array.isArray(data.memos)) state.memos = data.memos;
    if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    }
    input.value = "";
    renderMemosLists();
    renderTodayView();
    showToast("已记入备忘录", "success");
  } catch (err) {
    showToast(`添加备忘失败: ${err.message || err}`, "error");
  }
}

async function handleMemoOp(action, id, done = null, pinned = null) {
  try {
    const payload = { action, id };
    if (done !== null) payload.done = done;
    if (pinned !== null) payload.pinned = pinned;
    const res = await callBridgeApi("memos", "POST", payload);
    const data = res?.data || res;
    if (Array.isArray(data.memos)) state.memos = data.memos;
    if (Array.isArray(data.trash)) state.trash = data.trash;
    if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    }
    renderMemosLists();
    renderTrashList();
    renderTodayView();
    if (action === "delete") {
      showToast("备忘已移入回收站", "success");
    } else if (action === "pin" && data.message) {
      showToast(data.message, "success");
    }
  } catch (err) {
    showToast(`备忘操作失败: ${err.message || err}`, "error");
  }
}

function renderMemosLists() {
  const todayListEl = document.getElementById("todayMemoList");
  const tabListEl = document.getElementById("tabMemosList");
  const counterEl = document.getElementById("memosCounter");
  const unfinished = state.memos
    .filter((m) => !m.done)
    .slice()
    .sort((a, b) => (a.pinned ? 0 : 1) - (b.pinned ? 0 : 1));
  const sortedAll = state.memos
    .slice()
    .sort((a, b) => {
      const doneDiff = (a.done ? 1 : 0) - (b.done ? 1 : 0);
      if (doneDiff !== 0) return doneDiff;
      return (a.pinned ? 0 : 1) - (b.pinned ? 0 : 1);
    });
  if (counterEl) counterEl.textContent = String(unfinished.length);

  const renderInto = (el, items, emptyTip) => {
    if (!el) return;
    if (!items.length) {
      el.innerHTML = `<div class="empty-state">${emptyTip}</div>`;
      return;
    }
    el.innerHTML = "";
    for (const m of items) {
      const isPinned = Boolean(m.pinned) && !m.done;
      const row = document.createElement("div");
      row.className = `event-row ${m.done ? "is-muted-done" : ""} ${isPinned ? "is-pinned-memo" : ""}`;
      row.innerHTML = `
        <div class="event-info-main">
          <div class="event-title-line">
            ${isPinned ? `<span title="已置顶，优先进入 AI 视角">📌</span>` : ""}
            <span class="event-title-text" style="${m.done ? "text-decoration:line-through" : ""}">${escapeHtml(m.content)}</span>
          </div>
          <div class="event-meta-line"><span>🕒 ${escapeHtml(m.created_at || "")}</span></div>
        </div>
        <div class="timeline-controls">
          ${
            !m.done
              ? `<button type="button" class="btn btn-ghost btn-xs memo-pin-btn ${isPinned ? "is-active" : ""}" title="${
                  isPinned ? "取消置顶" : "置顶备忘（排在最前并优先进入 AI 看板）"
                }">${isPinned ? "取消置顶" : "📌 置顶"}</button>`
              : ""
          }
          <button type="button" class="btn btn-outline btn-xs memo-toggle-btn">${m.done ? "恢复" : "✓ 完成"}</button>
          <button type="button" class="btn btn-ghost btn-xs memo-del-btn">删</button>
        </div>
      `;
      row.querySelector(".memo-pin-btn")?.addEventListener("click", () => handleMemoOp("pin", m.id, null, !m.pinned));
      row.querySelector(".memo-toggle-btn").addEventListener("click", () => handleMemoOp("toggle", m.id, !m.done));
      row.querySelector(".memo-del-btn").addEventListener("click", () => handleMemoOp("delete", m.id));
      el.appendChild(row);
    }
  };

  renderInto(todayListEl, unfinished, "暂无未完成备忘");
  renderInto(tabListEl, sortedAll, "暂无备忘录记录");
}

async function handleTodayDailyTaskSubmit(e) {
  e.preventDefault();
  const title = document.getElementById("todayDailyTitle").value.trim();
  const timeVal = document.getElementById("todayDailyTime").value.trim();
  const remind = document.getElementById("todayDailyRemind").checked;
  if (!title) return;
  await addDailyTaskReq({ title, time: timeVal, remind, advance_min: 15 });
  document.getElementById("todayDailyTitle").value = "";
}

async function handleTabDailyTaskSubmit(e) {
  e.preventDefault();
  const title = document.getElementById("dtTitle").value.trim();
  const timeVal = document.getElementById("dtTime").value.trim();
  const remind = document.getElementById("dtRemind").checked;
  const advance_min = parseAdvanceMinutes(document.getElementById("dtAdvance").value, 15);
  const note = document.getElementById("dtNote").value.trim();
  if (!title) return;
  await addDailyTaskReq({ title, time: timeVal, remind, advance_min, note });
  document.getElementById("dtTitle").value = "";
  document.getElementById("dtNote").value = "";
}

async function addDailyTaskReq(payload) {
  try {
    const res = await callBridgeApi("daily_tasks", "POST", { action: "add", ...payload });
    const data = res?.data || res;
    if (Array.isArray(data.daily_tasks)) state.dailyTasks = data.daily_tasks;
    if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    renderDailyTasksLists();
    renderTodayView();
    showToast("已添加每日任务", "success");
  } catch (err) {
    showToast(`添加每日任务失败: ${err.message || err}`, "error");
  }
}

async function handleDailyTaskOp(action, id, extra = {}) {
  try {
    const res = await callBridgeApi("daily_tasks", "POST", { action, id, ...extra });
    const data = res?.data || res;
    if (Array.isArray(data.daily_tasks)) state.dailyTasks = data.daily_tasks;
    if (Array.isArray(data.trash)) state.trash = data.trash;
    if (data.day_overview) {
      state.dayOverview = data.day_overview;
    } else if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    renderDailyTasksLists();
    renderTrashList();
    renderTodayView();
    if (action === "delete") {
      showToast("周期任务已移入回收站", "success");
    }
  } catch (err) {
    showToast(`周期任务操作失败: ${err.message || err}`, "error");
  }
}

function syncDailyTaskModalRepeatUI() {
  const rt = document.getElementById("dtModalRepeatType")?.value || "daily";
  const intGroup = document.getElementById("dtModalIntervalGroup");
  const wdGroup = document.getElementById("dtModalWeekdaysGroup");
  if (intGroup) intGroup.style.display = rt === "interval" ? "flex" : "none";
  if (wdGroup) wdGroup.style.display = rt === "weekdays" ? "flex" : "none";
}

function openDailyTaskModal(taskObj = null) {
  const modal = document.getElementById("dailyTaskModal");
  if (!modal) return;
  const isEdit = Boolean(taskObj && taskObj.id);
  document.getElementById("dailyTaskModalTitle").textContent = isEdit ? "✏️ 编辑周期任务" : "＋ 新建周期任务";
  document.getElementById("dtModalId").value = isEdit ? taskObj.id : "";
  document.getElementById("dtModalTitle").value = isEdit ? taskObj.title || "" : "";
  document.getElementById("dtModalRepeatType").value = isEdit ? taskObj.repeat_type || "daily" : "daily";
  document.getElementById("dtModalIntervalDays").value = String(isEdit ? taskObj.interval_days || 2 : 2);

  const selectedWds = new Set(
    isEdit && Array.isArray(taskObj.repeat_weekdays) && taskObj.repeat_weekdays.length
      ? taskObj.repeat_weekdays.map(Number)
      : [1, 2, 3, 4, 5]
  );
  document.querySelectorAll(".dt-wd-pill").forEach((pill) => {
    const d = parseInt(pill.dataset.day || "0", 10);
    pill.classList.toggle("selected", selectedWds.has(d));
  });

  document.getElementById("dtModalStartDate").value = isEdit ? taskObj.start_date || "" : state.todayDate;
  document.getElementById("dtModalEndDate").value = isEdit ? taskObj.end_date || "" : "";
  document.getElementById("dtModalTime").value = isEdit ? taskObj.base_time || taskObj.time || "" : "";
  document.getElementById("dtModalRemind").checked = isEdit ? Boolean(taskObj.base_remind ?? taskObj.remind) : false;
  document.getElementById("dtModalAdvance").value = String(
    isEdit ? taskObj.base_advance_min ?? taskObj.advance_min ?? 15 : 15
  );
  document.getElementById("dtModalNote").value = isEdit ? taskObj.note || "" : "";
  document.getElementById("dtModalDescription").value = isEdit ? taskObj.description || "" : "";
  document.getElementById("dtModalChecklist").value =
    isEdit && Array.isArray(taskObj.checklist) ? taskObj.checklist.join("\n") : "";

  syncDailyTaskModalRepeatUI();
  modal.style.display = "flex";
}

async function handleDailyTaskModalSubmit(e) {
  e.preventDefault();
  const id = document.getElementById("dtModalId").value.trim();
  const title = document.getElementById("dtModalTitle").value.trim();
  if (!title) return showToast("请填写任务名称", "error");
  const repeat_type = document.getElementById("dtModalRepeatType").value || "daily";
  const interval_days = Math.max(1, parseInt(document.getElementById("dtModalIntervalDays").value || "2", 10) || 2);
  const repeat_weekdays = Array.from(document.querySelectorAll(".dt-wd-pill.selected"))
    .map((el) => parseInt(el.dataset.day || "0", 10))
    .filter((n) => n >= 1 && n <= 7);
  if (repeat_type === "weekdays" && !repeat_weekdays.length) {
    return showToast("请至少选择一个执行星期", "error");
  }
  const start_date = document.getElementById("dtModalStartDate").value.trim();
  const end_date = document.getElementById("dtModalEndDate").value.trim();
  const time = document.getElementById("dtModalTime").value.trim();
  const remind = document.getElementById("dtModalRemind").checked;
  const advance_min = parseAdvanceMinutes(document.getElementById("dtModalAdvance").value, 15);
  const note = document.getElementById("dtModalNote").value.trim();
  const description = document.getElementById("dtModalDescription").value.trim();
  const checklist = document
    .getElementById("dtModalChecklist")
    .value.split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);

  const payload = {
    action: id ? "edit" : "add",
    title,
    time,
    remind,
    advance_min,
    note,
    description,
    checklist,
    repeat_type,
    interval_days,
    repeat_weekdays,
    start_date,
    end_date,
  };
  if (id) payload.id = id;

  try {
    const res = await callBridgeApi("daily_tasks", "POST", payload);
    const data = res?.data || res;
    if (Array.isArray(data.daily_tasks)) state.dailyTasks = data.daily_tasks;
    if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    closeModal("dailyTaskModal");
    renderDailyTasksLists();
    renderTodayView();
    showToast(data.message || "周期任务已保存", "success");
  } catch (err) {
    showToast(`保存周期任务失败: ${err.message || err}`, "error");
  }
}

function renderDailyTasksLists() {
  const todayEl = document.getElementById("todayDailyTaskList");
  const tabEl = document.getElementById("tabDailyTasksList");
  const counterEl = document.getElementById("dailyTasksCounter");

  const todayAllTasks = Array.isArray(state.dayOverview?.daily_tasks)
    ? state.dayOverview.daily_tasks
    : (state.dailyTasks || []).filter((t) => t.scheduled_today !== false);
  const todayPendingTasks = todayAllTasks.filter((t) => !t.done_today);

  if (counterEl) {
    counterEl.textContent = String((state.dailyTasks || []).length);
  }

  const renderInto = (el, list, compact) => {
    if (!el) return;
    if (!list || !list.length) {
      el.innerHTML = `<div class="empty-state">${
        compact
          ? todayAllTasks.length
            ? "今日周期任务已全部打卡完成 🎉"
            : "当天没有安排周期任务。"
          : "暂无周期任务。点击右上角「新建详细周期任务」即可设置隔几天执行或详细任务要求。"
      }</div>`;
      return;
    }
    el.innerHTML = "";
    const dailyModOn = state.settings?.enable_daily_task_reminders !== false;
    for (const t of list) {
      const isDone = Boolean(t.done_today);
      const effRem = typeof t.effective_remind === "boolean" ? t.effective_remind : Boolean(t.remind && t.time && dailyModOn);
      const modeBadge = t.time
        ? effRem
          ? `<span class="phase-badge upcoming">🔔 必达 ${escapeHtml(t.time)}</span>`
          : `<span class="phase-badge">🔕 定时 ${escapeHtml(t.time)}</span>`
        : `<span class="phase-badge">🌿 弹性关心</span>`;
      const repeatBadge = `<span class="repeat-cycle-badge">${escapeHtml(t.repeat_label || "每天")}</span>`;
      const restBadge =
        !compact && t.scheduled_today === false ? `<span class="phase-badge ended">今日休息</span>` : "";
      const overrideBadge =
        compact && t.is_day_override
          ? `<button type="button" class="day-override-badge day-override-btn" title="仅今日临时修改，点击撤回">仅今日 ×</button>`
          : "";
      const descHtml = t.description
        ? `<div class="task-desc-block">${escapeHtml(t.description)}</div>`
        : "";
      const ckHtml = buildTaskChecklistHtml(t.id, t.checklist, t.checklist_done_indices);

      const row = document.createElement("div");
      row.className = `event-row ${isDone ? "is-muted-done" : ""}`;
      row.innerHTML = `
        <div class="event-info-main">
          <div class="event-title-line">
            <span class="event-title-text" style="${isDone ? "text-decoration:line-through" : ""}">${escapeHtml(t.title)}</span>
            ${repeatBadge}
            ${modeBadge}
            ${restBadge}
            ${overrideBadge}
            <span class="stat-chip">🔥 ${t.streak || 0}次</span>
          </div>
          ${t.note ? `<div class="event-meta-line"><span>💬 ${escapeHtml(t.note)}</span></div>` : ""}
          ${descHtml}
          ${ckHtml}
        </div>
        <div class="timeline-controls">
          ${
            !compact && t.time
              ? `<label class="switch-pill" title="切换模板默认准点必达闹钟开关">
                   <input type="checkbox" class="dt-remind-switch" ${t.remind ? "checked" : ""} />
                   <span class="slider"></span>
                 </label>`
              : ""
          }
          ${!compact ? `<button type="button" class="btn btn-outline btn-xs dt-edit-btn">✏️ 编辑</button>` : ""}
          <button type="button" class="btn btn-outline btn-xs dt-done-btn">${isDone ? "已打卡" : "✓ 打卡"}</button>
          ${!compact ? `<button type="button" class="btn btn-ghost btn-xs dt-del-btn" title="移入回收站">🗑️ 移入</button>` : ""}
        </div>
      `;
      attachChecklistHandlers(row, t.id);
      row.querySelector(".day-override-btn")?.addEventListener("click", () => clearDayDailyTaskOverride(t.id));
      row.querySelector(".dt-done-btn").addEventListener("click", () =>
        handleDailyTaskOp("toggle_done", t.id, { done: !isDone, date: state.todayDate })
      );
      if (!compact && t.time) {
        row.querySelector(".dt-remind-switch")?.addEventListener("change", (ev) =>
          handleDailyTaskOp("toggle_remind", t.id, { remind: ev.target.checked })
        );
      }
      if (!compact) {
        row.querySelector(".dt-edit-btn")?.addEventListener("click", () => openDailyTaskModal(t));
        row.querySelector(".dt-del-btn")?.addEventListener("click", () => handleDailyTaskOp("delete", t.id));
      }
      el.appendChild(row);
    }
  };

  renderInto(todayEl, todayPendingTasks, true);
  renderInto(tabEl, state.dailyTasks, false);
}

// ==================== 回收站管理 ====================

function renderTrashList() {
  const container = document.getElementById("trashListContainer");
  const counterEl = document.getElementById("trashCounter");
  const retSelect = document.getElementById("trashRetentionSelect");
  const items = Array.isArray(state.trash) ? state.trash : [];

  if (counterEl) counterEl.textContent = String(items.length);
  if (retSelect && state.settings?.trash_retention_days) {
    const val = String(state.settings.trash_retention_days);
    if (Array.from(retSelect.options).some((o) => o.value === val)) {
      retSelect.value = val;
    }
  }
  if (!container) return;

  if (!items.length) {
    container.innerHTML = `<div class="empty-state">回收站空空如也。删除的单次日程、停课、周期任务和备忘会先暂存于此。</div>`;
    return;
  }

  container.innerHTML = "";
  for (const item of items) {
    const row = document.createElement("div");
    row.className = "event-row";
    row.innerHTML = `
      <div class="event-info-main">
        <div class="event-title-line">
          <span class="event-type-tag">${escapeHtml(item.kind_label || "🗑️ 已删除")}</span>
          <span class="event-title-text">${escapeHtml(item.title || "")}</span>
          <span class="trash-expire-badge">剩余 ${item.remaining_days || 7} 天自动清除</span>
        </div>
        <div class="event-meta-line">
          ${item.summary ? `<span>📌 ${escapeHtml(item.summary)}</span>` : ""}
          ${item.deleted_at ? `<span>🗑️ 移入时间：${escapeHtml(item.deleted_at)}</span>` : ""}
        </div>
      </div>
      <div class="timeline-controls">
        <button type="button" class="btn btn-outline btn-xs trash-restore-btn">↩️ 恢复</button>
        <button type="button" class="btn btn-danger btn-xs trash-purge-btn">彻底删除</button>
      </div>
    `;
    row.querySelector(".trash-restore-btn").addEventListener("click", () => handleRestoreTrash(item.trash_id));
    row.querySelector(".trash-purge-btn").addEventListener("click", () => handleDeleteTrash(item.trash_id));
    container.appendChild(row);
  }
}

async function applyTrashApiResponse(res) {
  const data = res?.data || res;
  if (Array.isArray(data.trash)) state.trash = data.trash;
  if (Array.isArray(data.events)) state.events = data.events;
  if (Array.isArray(data.daily_tasks)) state.dailyTasks = data.daily_tasks;
  if (Array.isArray(data.memos)) state.memos = data.memos;
  if (data.settings) state.settings = { ...state.settings, ...data.settings };
  if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
    state.dayOverview = data.today_overview;
  } else {
    await loadDayOverview();
  }
  syncAdvanceStatsFromPayload(data);
  renderTrashList();
  renderScheduleGrid();
  renderEventsList();
  renderDailyTasksLists();
  renderMemosLists();
  renderTodayView();
  return data;
}

async function handleRestoreTrash(trashId) {
  try {
    const res = await callBridgeApi("trash", "POST", { action: "restore", trash_id: trashId });
    const data = await applyTrashApiResponse(res);
    showToast(data.message || "已从回收站恢复", "success");
  } catch (err) {
    showToast(`恢复失败: ${err.message || err}`, "error");
  }
}

async function handleDeleteTrash(trashId) {
  try {
    const res = await callBridgeApi("trash", "POST", { action: "delete", trash_id: trashId });
    const data = await applyTrashApiResponse(res);
    showToast(data.message || "已彻底删除", "success");
  } catch (err) {
    showToast(`彻底删除失败: ${err.message || err}`, "error");
  }
}

async function handleEmptyTrash() {
  const btn = document.getElementById("emptyTrashBtn");
  if (!btn) return;
  if (!state.trash.length) return showToast("回收站本来就是空的", "info");
  if (btn.dataset.confirming !== "1") {
    btn.dataset.confirming = "1";
    btn.textContent = "⚠️ 再次点击确认清空";
    clearTimeout(state.emptyTrashConfirmTimer);
    state.emptyTrashConfirmTimer = setTimeout(() => {
      btn.dataset.confirming = "0";
      btn.textContent = "🔥 清空回收站";
    }, 3000);
    return;
  }
  btn.dataset.confirming = "0";
  btn.textContent = "🔥 清空回收站";
  clearTimeout(state.emptyTrashConfirmTimer);
  try {
    const res = await callBridgeApi("trash", "POST", { action: "empty" });
    const data = await applyTrashApiResponse(res);
    showToast(data.message || "已清空回收站", "success");
  } catch (err) {
    showToast(`清空回收站失败: ${err.message || err}`, "error");
  }
}

async function handleArchiveCompletedEvents() {
  try {
    const res = await callBridgeApi("events/save", "POST", { action: "archive_completed" });
    const data = await applyTrashApiResponse(res);
    showToast(data.message || "已清理完成日程", "success");
  } catch (err) {
    showToast(`清理失败: ${err.message || err}`, "error");
  }
}

async function handleTrashRetentionChange(e) {
  const days = parseInt(e.target.value || "7", 10) || 7;
  try {
    const res = await callBridgeApi("trash", "POST", { action: "set_retention", days });
    const data = await applyTrashApiResponse(res);
    showToast(data.message || `已设置保留 ${days} 天`, "success");
  } catch (err) {
    showToast(`更新保留天数失败: ${err.message || err}`, "error");
  }
}

function renderProactiveTab() {
  const badge = document.getElementById("proactiveEngineBadge");
  if (badge) {
    badge.textContent = state.proactiveRunning ? "🟢 后台巡检运行中" : "⚪ 后台引擎已关闭";
  }

  const ss = state.sessionState || {};
  const sessSelect = document.getElementById("proactiveSessionSelect");
  const sessHint = document.getElementById("proactiveSessionHint");
  if (sessSelect) {
    const sessions = ss.sessions || {};
    const entries = Object.entries(sessions);
    if (!entries.length) {
      sessSelect.innerHTML = `<option value="">（暂无私聊记录，请先给机器人发送一条私聊）</option>`;
    } else {
      const currentTarget = ss.pinned_umo || ss.active_umo || "";
      sessSelect.innerHTML = entries
        .map(([umo, info]) => {
          const label = [info.platform, info.sender_name, umo].filter(Boolean).join(" · ");
          const sel = umo === currentTarget ? "selected" : "";
          return `<option value="${escapeHtml(umo)}" ${sel}>${escapeHtml(label)}</option>`;
        })
        .join("");
    }
  }
  if (sessHint) {
    if (ss.pinned_umo) {
      sessHint.textContent = `🔒 已锁定目标会话：${ss.pinned_umo}（其他好友私聊不会覆盖）`;
    } else if (ss.active_umo) {
      sessHint.textContent = `🔓 当前未锁定，自动跟随最近私聊：${ss.active_umo}（建议点右侧按钮锁定，防其他好友私聊劫持）`;
    } else {
      sessHint.textContent = "尚未绑定私聊会话：请先用 QQ / Telegram / 微信给机器人发一条私聊消息。";
    }
  }

  const st = state.settings || {};
  const jm = state.jevMode || {};
  const provSel = document.getElementById("psJevProviderSelect");
  if (provSel) {
    const curPid = st.jev_provider_id || "";
    const allSources = Array.isArray(state.availableProviders) ? state.availableProviders : [];
    const dmSources = allSources.filter((p) => p.group === "decision" || p.is_decision_model);
    const llmSources = allSources.filter((p) => p.group !== "decision" && !p.is_decision_model);

    let html = `<option value="">✨ 自动识别（优先 AstrBot 原生决策模型）</option>`;
    if (dmSources.length) {
      html += `<optgroup label="🧠 AstrBot 原生决策模型 / 专用决策源 (${dmSources.length})">`;
      html += dmSources
        .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.label)}</option>`)
        .join("");
      html += `</optgroup>`;
    }
    if (llmSources.length) {
      html += `<optgroup label="💬 AstrBot 原生大语言模型 (${llmSources.length})">`;
      html += llmSources
        .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.label)}</option>`)
        .join("");
      html += `</optgroup>`;
    }
    html += `<option value="manual">✏️ 强制使用下方手动直配接口</option>`;
    provSel.innerHTML = html;
    provSel.value = curPid;
  }

  const baseEl = document.getElementById("psJevApiBase");
  const modelEl = document.getElementById("psJevModel");
  const keyInputEl = document.getElementById("psJevApiKey");
  const keyStatusEl = document.getElementById("psJevKeyStatus");
  if (baseEl) baseEl.value = st.jev_api_base || jm.manual_api_base || "";
  if (modelEl) modelEl.value = st.jev_model || jm.manual_model || "";
  if (keyInputEl) keyInputEl.value = "";
  const hasKey = Boolean(st.has_jev_api_key || jm.has_manual_key);
  const masked = st.jev_api_key_masked || jm.manual_key_masked || "";
  if (keyStatusEl) {
    keyStatusEl.textContent = hasKey ? `✓ 已保存 (${masked})` : "";
  }
  const manualDetails = document.getElementById("manualEndpointDetails");
  if (manualDetails) {
    manualDetails.open = Boolean(
      st.jev_provider_id === "manual" || st.jev_api_base || jm.manual_api_base || hasKey
    );
  }
  state.clearJevKeyPending = false;
  if (document.getElementById("psJevThreshold")) document.getElementById("psJevThreshold").value = String(st.jev_threshold ?? 0.65);
  if (document.getElementById("psQuietHours")) document.getElementById("psQuietHours").value = st.quiet_hours || "";
  if (document.getElementById("psJevInterval")) document.getElementById("psJevInterval").value = String(st.jev_check_interval_min ?? 45);
  if (document.getElementById("psCooldownHours")) document.getElementById("psCooldownHours").value = String(st.chat_cooldown_hours ?? 3.0);
  if (document.getElementById("psJevTimeout")) document.getElementById("psJevTimeout").value = String(st.jev_timeout_sec ?? 25);
  if (document.getElementById("psJevContextTurns")) document.getElementById("psJevContextTurns").value = String(st.jev_context_turns ?? 4);
  if (document.getElementById("psMaxDailyProactive")) document.getElementById("psMaxDailyProactive").value = String(st.max_daily_proactive ?? 0);
  if (document.getElementById("psEnableProactive")) document.getElementById("psEnableProactive").checked = Boolean(st.enable_proactive_reminder);
  if (document.getElementById("psEnableCourseRem")) document.getElementById("psEnableCourseRem").checked = st.enable_course_reminders !== false;
  if (document.getElementById("psEnableSchedRem")) document.getElementById("psEnableSchedRem").checked = st.enable_schedule_reminders !== false;
  if (document.getElementById("psEnableDailyRem")) document.getElementById("psEnableDailyRem").checked = st.enable_daily_task_reminders !== false;
  if (document.getElementById("psDefaultCourseAdv")) document.getElementById("psDefaultCourseAdv").value = String(st.default_course_advance_min ?? 30);
  if (document.getElementById("psDefaultSchedAdv")) document.getElementById("psDefaultSchedAdv").value = String(st.default_schedule_advance_min ?? 30);
  if (document.getElementById("psEnableBanner")) document.getElementById("psEnableBanner").checked = st.enable_context_banner !== false;
  if (document.getElementById("psWakeupMode")) document.getElementById("psWakeupMode").value = st.wakeup_mode || "auto";
  const wakeupHintEl = document.getElementById("psWakeupModeHint");
  if (wakeupHintEl) {
    const wi = state.wakeupModeInfo;
    if (wi && wi.label) {
      const envBadge = wi.agent_turn_supported ? "✓ 当前 AstrBot 已支持 ctx.agent.run_turn" : "ℹ 当前 AstrBot 尚未提供 ctx.agent.run_turn";
      wakeupHintEl.textContent = `${envBadge} · 当前生效：${wi.label}`;
    } else {
      wakeupHintEl.textContent = "自动识别：AstrBot ≥ v4.30 优先走官方完整 Agent 工作流（支持全部工具/MCP/记忆与事件溯源），旧版自动回退经典直连模式。";
    }
  }
  if (document.getElementById("psMuteHardQuiet")) document.getElementById("psMuteHardQuiet").checked = Boolean(st.mute_hard_reminders_in_quiet);
  if (document.getElementById("psPauseBusy")) document.getElementById("psPauseBusy").checked = st.pause_jev_during_busy !== false;
  if (document.getElementById("psEnableJev")) document.getElementById("psEnableJev").checked = st.enable_jev_sentinel !== false;
  if (document.getElementById("psJevFallback")) document.getElementById("psJevFallback").checked = Boolean(st.jev_fallback_to_main_llm);
  if (document.getElementById("psHealthEnabled")) document.getElementById("psHealthEnabled").checked = Boolean(st.health_integration_enabled);
  if (document.getElementById("psHealthRestDnd")) document.getElementById("psHealthRestDnd").checked = st.health_rest_dnd_enabled !== false;
  if (document.getElementById("psHealthSnapshotPath")) document.getElementById("psHealthSnapshotPath").value = st.health_snapshot_path || "";
  if (document.getElementById("psHealthTtlMin")) document.getElementById("psHealthTtlMin").value = String(st.health_snapshot_ttl_min ?? 240);
  renderHealthStatusBadge();
  renderAdvanceSyncStatus();
  state.settingsBaseline = readSettingsFormSnapshot();
  syncSettingsDirtyState();

  const modeHint = document.getElementById("psJevModeHint");
  if (modeHint && state.jevMode) {
    modeHint.textContent = `当前命中：${state.jevMode.label || "未检测"}（已发现 ${jm.decision_source_count ?? 0} 个专用决策模型 · ${jm.llm_source_count ?? 0} 个大语言模型）`;
  }

  const logsEl = document.getElementById("jevLogsContainer");
  if (logsEl) {
    renderJevLogs();
  }
}

function renderHealthStatusBadge() {
  const badge = document.getElementById("psHealthStatusBadge");
  const pathInp = document.getElementById("psHealthSnapshotPath");
  const consumedHint = document.getElementById("psHealthConsumedHint");
  const hs = state.healthStatus;
  if (!hs) {
    if (badge) {
      badge.className = "health-status-banner is-muted";
      badge.textContent = "⚪ 未启用健康快照联动（开启后仅作用于轨道 B 决策哨兵）";
    }
    if (consumedHint) consumedHint.textContent = "";
    return;
  }
  if (badge) {
    let cls = "is-muted";
    if (hs.status === "ok") cls = hs.is_stale || hs.rest_suppressed ? "is-warn" : "is-ok";
    else if (hs.status === "session_not_pinned") cls = "is-locked";
    else if (hs.enabled) cls = "is-warn";
    badge.className = `health-status-banner ${cls}`;
    badge.textContent = hs.badge_text || hs.reason || "健康快照状态未知";
  }
  if (pathInp && hs.default_path) {
    pathInp.placeholder = `留空自动探测：${hs.default_path}`;
  }
  if (consumedHint) {
    const cnt = Number(hs.consumed_count || 0);
    consumedHint.textContent = cnt > 0 ? `当前已记录 ${cnt} 条已消费指纹` : "当前无已消费指纹";
  }
}

async function handleRefreshHealthStatus() {
  try {
    const res = await callBridgeApi("proactive/settings", "POST", { action: "refresh_health_status" });
    const data = res?.data || res;
    if (data.health_status) state.healthStatus = data.health_status;
    renderHealthStatusBadge();
    showToast(data.message || "已刷新健康快照状态", "success");
  } catch (err) {
    showToast(`刷新健康状态失败: ${err.message || err}`, "error");
  }
}

async function handleResetHealthFingerprints() {
  try {
    const res = await callBridgeApi("proactive/settings", "POST", { action: "reset_health_fingerprints" });
    const data = res?.data || res;
    if (data.health_status) state.healthStatus = data.health_status;
    renderHealthStatusBadge();
    showToast(data.message || "已重置已消费健康事件指纹", "success");
  } catch (err) {
    showToast(`重置指纹失败: ${err.message || err}`, "error");
  }
}

function formatJudgeProtoLabel(proto) {
  const p = String(proto || "");
  if (p === "astrbot_decision") return "AstrBot 原生决策";
  if (p === "astrbot_llm") return "AstrBot 原生模型";
  if (p === "health_rest_dnd") return "健康休息拦截";
  return p;
}

function renderJevLogs() {
  const logsEl = document.getElementById("jevLogsContainer");
  const countEl = document.getElementById("jevLogsCount");
  const starredCountEl = document.getElementById("jevLogsStarredCount");
  const pagEl = document.getElementById("jevLogsPagination");
  const pageInfoEl = document.getElementById("jevLogsPageInfo");
  const pageSizeSel = document.getElementById("jevLogPageSizeSelect");
  const firstBtn = document.getElementById("jevLogsFirstBtn");
  const prevBtn = document.getElementById("jevLogsPrevBtn");
  const nextBtn = document.getElementById("jevLogsNextBtn");
  const lastBtn = document.getElementById("jevLogsLastBtn");
  const allLogs = Array.isArray(state.sessionState?.jev_logs) ? state.sessionState.jev_logs : [];
  const starredLogsCount = allLogs.filter((lg) => Boolean(lg?.starred)).length;

  if (countEl) countEl.textContent = String(allLogs.length);
  if (starredCountEl) starredCountEl.textContent = String(starredLogsCount);
  if (state.logFilter === "trash") {
    state.logFilter = "all";
  }
  if (!logsEl) return;

  const isTestEntry = (lg) =>
    lg?.protocol === "manual_test" || String(lg?.topic_hint || "").includes("[manual_test]");

  const indexed = allLogs.map((log, origIndex) => ({ log, origIndex }));
  const filtered = indexed.filter(({ log }) => {
    if (state.logFilter === "sent") return Boolean(log?.should_reach_out);
    if (state.logFilter === "skip") return !log?.should_reach_out;
    if (state.logFilter === "test") return isTestEntry(log);
    if (state.logFilter === "starred") return Boolean(log?.starred);
    return true;
  });

  if (!filtered.length) {
    if (pagEl) pagEl.style.display = "none";
    let emptyMsg = "暂无决策模型评估日志。开启主动引擎或点击“立即测一次判别打分”即可查看。";
    if (state.logFilter === "starred") {
      emptyMsg = "暂无收藏日志，点击任意日志右侧 ☆ 即可加入收藏夹（永久保留，免疫 100 条淘汰与清空）。";
    } else if (allLogs.length) {
      emptyMsg = "当前筛选条件下暂无评估记录。";
    }
    logsEl.innerHTML = `<div class="empty-state">${emptyMsg}</div>`;
    return;
  }

  const pageSize = Math.max(1, Number(state.logPageSize) || 10);
  const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize));
  state.logPage = Math.max(1, Math.min(Number(state.logPage) || 1, totalPages));
  const startIdx = (state.logPage - 1) * pageSize;
  const pageItems = filtered.slice(startIdx, startIdx + pageSize);

  if (pagEl) {
    pagEl.style.display = "flex";
    if (pageInfoEl) pageInfoEl.textContent = `第 ${state.logPage} / ${totalPages} 页 · 共 ${filtered.length} 条`;
    if (pageSizeSel) pageSizeSel.value = String(pageSize);
    if (firstBtn) firstBtn.disabled = state.logPage <= 1;
    if (prevBtn) prevBtn.disabled = state.logPage <= 1;
    if (nextBtn) nextBtn.disabled = state.logPage >= totalPages;
    if (lastBtn) lastBtn.disabled = state.logPage >= totalPages;
  }

  const thresholdNum = Number(state.settings?.jev_threshold ?? 0.65);
  const thresholdTwo = thresholdNum.toFixed(2);
  logsEl.innerHTML = "";
  for (const { log, origIndex } of pageItems) {
    const isTest = isTestEntry(log);
    const proto = String(log.protocol || "");
    const isAlarm = proto.endsWith("_alarm");
    const isLlmProto = proto === "openai_chat" || proto === "astrbot_llm";
    const probLabel = isLlmProto ? "意愿分" : "概率";
    const isParseError = Boolean(log.parse_error || log.truncated);
    let probStr = "";
    let probMeterHtml = "";
    if (typeof log.probability === "number") {
      const pTwo = log.probability.toFixed(2);
      const pFmt =
        pTwo === thresholdTwo && Math.abs(log.probability - thresholdNum) > 1e-9
          ? String(Number(log.probability.toFixed(4)))
          : pTwo;
      probStr = ` · ${probLabel} ${pFmt}`;
      const probPct = Math.max(0, Math.min(100, log.probability * 100));
      const threshPct = Math.max(0, Math.min(100, thresholdNum * 100));
      const isPass = log.probability >= thresholdNum;
      probMeterHtml = `<span class="log-prob-meter" title="${probLabel} ${pFmt} / 阈值 ${thresholdTwo}">
        <span class="log-prob-track">
          <span class="log-prob-fill ${isPass ? "is-pass" : "is-below"}" style="width: ${probPct.toFixed(1)}%;"></span>
          <span class="log-prob-threshold" style="left: ${threshPct.toFixed(1)}%;"></span>
        </span>
        <span class="log-prob-text">${escapeHtml(pFmt)} / ${escapeHtml(thresholdTwo)}</span>
      </span>`;
    }
    const protoStr = proto ? ` · ${formatJudgeProtoLabel(proto)}` : "";
    const tagClass = isTest ? "test-tag" : isAlarm ? "alarm-tag" : log.should_reach_out ? "custom" : "";
    const statusBorderClass = isTest
      ? "log-status-test"
      : isAlarm
      ? "log-status-alarm"
      : log.should_reach_out
      ? "log-status-sent"
      : "log-status-skip";
    const tagText = isTest
      ? "🧪 手动测试"
      : isAlarm
      ? "🔔 闹钟必达"
      : isParseError
      ? "⚠️ 解析异常"
      : log.should_reach_out
      ? "✅ 放行搭话"
      : "⏸️ 暂不打扰";
    const repeatCount = Number(log.repeat_count || 1);
    const firstTime = String(log.first_time || "").trim();
    const curTime = String(log.time || "").trim();
    let timeDisplay = curTime;
    if (repeatCount > 1 && firstTime && curTime && firstTime !== curTime) {
      const sameDay = firstTime.slice(0, 10) === curTime.slice(0, 10);
      timeDisplay = sameDay ? `${firstTime.slice(0, 16)} ~ ${curTime.slice(11, 16)}` : `${firstTime.slice(0, 16)} ~ ${curTime.slice(0, 16)}`;
    }
    const repeatBadgeHtml =
      repeatCount > 1
        ? `<span class="log-repeat-badge" title="连续 ${repeatCount} 次同类暂不打扰已自动折叠（${escapeHtml(
            firstTime || curTime
          )} ~ ${escapeHtml(curTime)}）">×${repeatCount} 连续拦截</span>`
        : "";
    const fullText = String(log.sent_full || log.sent_preview || "").trim();
    const previewHtml = fullText
      ? `<div class="event-meta-line"><span>📨 ${escapeHtml(String(log.sent_preview || fullText).slice(0, 140))}${
          fullText.length > 140 ? "…" : ""
        }</span></div>`
      : "";
    const explainText = String(log.verdict_explain || log.reason || "").trim();
    const explainHtml = explainText
      ? `<div class="log-explain-line">💡 ${escapeHtml(explainText)}</div>`
      : "";
    const hm = log.health_meta && typeof log.health_meta === "object" ? log.health_meta : null;
    let healthLineHtml = "";
    if (hm) {
      const hParts = [];
      if (hm.loaded) {
        if (Number(hm.metric_count) > 0) {
          hParts.push(`已读取 ${hm.metric_count} 项指标`);
        }
        hParts.push(`同步于 ${hm.sync_age_label || "未知"}`);
        if (Array.isArray(hm.fresh_events) && hm.fresh_events.length) {
          hParts.push(`重点事件：${hm.fresh_events.join("；")}`);
        }
        if (hm.rest_suppressed) hParts.push("休息防打扰已拦截");
        else if (hm.rest_hint === "likely_resting") hParts.push("rest_hint=likely_resting");
      } else {
        hParts.push(`已降级(${hm.status || hm.reason || "unavailable"})`);
      }
      if (Array.isArray(hm.consumed_fingerprints) && hm.consumed_fingerprints.length) {
        hParts.push(`已消费 ${hm.consumed_fingerprints.length} 条指纹`);
      }
      healthLineHtml = `<div class="log-health-line">💓 健康联动：${escapeHtml(hParts.join(" · "))}</div>`;
    }
    const logKey = String(log.id || `${log.time || ""}_${origIndex}`);
    const isExpanded = state.expandedLogKeys.has(logKey);

    const contextSnap = String(log.status_card || log.trigger_reason || "").trim();
    const innerThought = String(log.inner_thought || "").trim();
    const healthDetailHtml = hm
      ? `<div class="log-detail-section">
           <div class="log-detail-label">💓 健康感知联动观测</div>
           <pre class="log-detail-pre">${escapeHtml(
             [
               `快照读取：${hm.loaded ? "成功" : "未生效/降级"} (${hm.status || "-"})`,
               hm.reason ? `说明：${hm.reason}` : "",
               hm.loaded ? `已读取指标：${Number(hm.metric_count || 0)} 项` : "",
               hm.loaded ? `新鲜度：${hm.sync_age_label || "未知"}${hm.snapshot_age_min != null ? `（快照生成 ${hm.snapshot_age_min} 分钟前）` : ""}${hm.is_stale ? " [偏旧]" : ""}` : "",
               hm.loaded ? `休息提示：${hm.rest_hint || "unknown"}${hm.rest_suppressed ? "（已触发前置防打扰拦截）" : ""}` : "",
               hm.loaded ? `重点变动事件：${Array.isArray(hm.fresh_events) && hm.fresh_events.length ? hm.fresh_events.join("；") : "无"}` : "",
               `本次消费指纹：${Array.isArray(hm.consumed_fingerprints) && hm.consumed_fingerprints.length ? hm.consumed_fingerprints.join(", ") : "无"}`,
             ]
               .filter(Boolean)
               .join("\n")
           )}</pre>
         </div>`
      : "";
    const detailHtml = isExpanded
      ? `<div class="log-detail-panel">
          ${healthDetailHtml}
          ${
            innerThought
              ? `<div class="log-detail-section">
                   <div class="log-detail-label">💭 模型内心权衡</div>
                   <pre class="log-detail-pre">${escapeHtml(innerThought)}</pre>
                 </div>`
              : ""
          }
          ${
            explainText
              ? `<div class="log-detail-section">
                   <div class="log-detail-label">💡 判定说明</div>
                   <pre class="log-detail-pre">${escapeHtml(explainText)}</pre>
                 </div>`
              : ""
          }
          ${
            fullText
              ? `<div class="log-detail-section">
                   <div class="log-detail-label">📨 完整推送正文（未截断）</div>
                   <pre class="log-detail-pre">${escapeHtml(fullText)}</pre>
                 </div>`
              : ""
          }
          ${
            contextSnap
              ? `<div class="log-detail-section">
                   <div class="log-detail-label">📋 ${log.status_card ? "当时喂给决策模型的完整上下文快照" : "闹钟/测试触发依据"}</div>
                   <pre class="log-detail-pre">${escapeHtml(contextSnap)}</pre>
                 </div>`
              : ""
          }
        </div>`
      : "";

    const isStarred = Boolean(log.starred);
    const actionsHtml = `<button type="button" class="btn btn-ghost btn-xs log-star-btn ${isStarred ? "is-starred" : ""}" title="${
      isStarred ? "取消收藏（参与最近 100 条滚动淘汰）" : "加入收藏夹（永久保留，免疫 100 条淘汰与清空）"
    }">${isStarred ? "⭐" : "☆"}</button>
       <button type="button" class="btn btn-outline btn-xs log-expand-btn">${isExpanded ? "▾ 收起" : "▸ 详情"}</button>
       <button type="button" class="btn btn-ghost btn-xs log-del-btn" title="删除该条评估日志">×</button>`;

    const row = document.createElement("div");
    row.className = `event-row log-card-clickable ${statusBorderClass} ${isStarred ? "log-card-starred" : ""}`;
    row.innerHTML = `
      <div class="log-card-top">
        <div class="event-info-main">
          <div class="event-title-line">
            <span class="event-type-tag ${tagClass}">${tagText}</span>
            <span class="event-title-text">${escapeHtml(log.topic_hint || log.reason || "评估完成")}</span>
            ${repeatBadgeHtml}
            ${probMeterHtml}
          </div>
          <div class="event-meta-line">
            <span>🕒 ${escapeHtml(timeDisplay)}${escapeHtml(probStr)}${escapeHtml(protoStr)}</span>
            ${log.reason ? `<span>📊 ${escapeHtml(log.reason)}</span>` : ""}
          </div>
          ${explainHtml}
          ${healthLineHtml}
          ${previewHtml}
        </div>
        <div class="timeline-controls">
          ${actionsHtml}
        </div>
      </div>
      ${detailHtml}
    `;
    const toggleExpand = () => {
      if (state.expandedLogKeys.has(logKey)) {
        state.expandedLogKeys.delete(logKey);
      } else {
        state.expandedLogKeys.add(logKey);
      }
      renderJevLogs();
    };
    row.querySelector(".log-card-top").addEventListener("click", (ev) => {
      if (
        ev.target.closest(".log-star-btn") ||
        ev.target.closest(".log-del-btn") ||
        ev.target.closest(".log-expand-btn")
      ) {
        return;
      }
      toggleExpand();
    });
    row.querySelector(".log-expand-btn")?.addEventListener("click", (ev) => {
      ev.stopPropagation();
      toggleExpand();
    });
    row.querySelector(".log-star-btn")?.addEventListener("click", (ev) => {
      ev.stopPropagation();
      handleToggleStarLog(log.id || "", origIndex, !isStarred);
    });
    row.querySelector(".log-del-btn")?.addEventListener("click", (ev) => {
      ev.stopPropagation();
      handleDeleteJevLog(log.id || "", origIndex);
    });
    logsEl.appendChild(row);
  }
}

async function handleDeleteJevLog(logId, index) {
  try {
    const res = await callBridgeApi("proactive/settings", "POST", {
      action: "delete_log",
      id: logId,
      index,
    });
    const data = res?.data || res;
    if (data.session_state) state.sessionState = data.session_state;
    renderJevLogs();
    showToast(data.message || "已删除该条评估日志", "success");
  } catch (err) {
    showToast(`删除日志失败: ${err.message || err}`, "error");
  }
}

async function handleToggleStarLog(logId, index, starred) {
  try {
    const res = await callBridgeApi("proactive/settings", "POST", {
      action: "toggle_star_log",
      id: logId,
      index,
      starred,
    });
    const data = res?.data || res;
    if (data.session_state) state.sessionState = data.session_state;
    renderJevLogs();
    showToast(data.message || (starred ? "已加入收藏夹" : "已取消收藏"), "success");
  } catch (err) {
    showToast(`收藏操作失败: ${err.message || err}`, "error");
  }
}

async function handleClearSkipLogs() {
  try {
    const res = await callBridgeApi("proactive/settings", "POST", { action: "clear_skip_logs" });
    const data = res?.data || res;
    if (data.session_state) state.sessionState = data.session_state;
    renderJevLogs();
    showToast(data.message || "已清除未收藏「暂不打扰」日志", "success");
  } catch (err) {
    showToast(`清理失败: ${err.message || err}`, "error");
  }
}

async function handleClearTestLogs() {
  try {
    const res = await callBridgeApi("proactive/settings", "POST", { action: "clear_test_logs" });
    const data = res?.data || res;
    if (data.session_state) state.sessionState = data.session_state;
    renderJevLogs();
    showToast(data.message || "已清理手动测试日志", "success");
  } catch (err) {
    showToast(`清理失败: ${err.message || err}`, "error");
  }
}

async function handleClearAllLogs() {
  const btn = document.getElementById("clearAllLogsBtn");
  if (!btn) return;
  const allLogs = Array.isArray(state.sessionState?.jev_logs) ? state.sessionState.jev_logs : [];
  const unstarredCount = allLogs.filter((lg) => !lg?.starred).length;
  if (!allLogs.length) return showToast("当前没有评估日志", "info");
  if (!unstarredCount) return showToast("当前均为已收藏日志，不会在清空中被移除", "info");
  if (btn.dataset.confirming !== "1") {
    btn.dataset.confirming = "1";
    btn.textContent = "⚠️ 再点确认清空";
    clearTimeout(state.clearLogsConfirmTimer);
    state.clearLogsConfirmTimer = setTimeout(() => {
      btn.dataset.confirming = "0";
      btn.textContent = "🧹 清空日志";
    }, 3000);
    return;
  }
  btn.dataset.confirming = "0";
  btn.textContent = "🧹 清空日志";
  clearTimeout(state.clearLogsConfirmTimer);
  try {
    const res = await callBridgeApi("proactive/settings", "POST", { action: "clear_logs" });
    const data = res?.data || res;
    if (data.session_state) state.sessionState = data.session_state;
    renderJevLogs();
    showToast(data.message || "已清空未收藏评估日志", "success");
  } catch (err) {
    showToast(`清空日志失败: ${err.message || err}`, "error");
  }
}

function setSettingsDirty(isDirty) {
  const el = document.getElementById("settingsDirtyBadge");
  const revertBtn = document.getElementById("revertSettingsBtn");
  if (el) el.style.display = isDirty ? "inline-flex" : "none";
  if (revertBtn) revertBtn.style.display = isDirty ? "inline-flex" : "none";
}

function readSettingsFormSnapshot() {
  const normFloat = (id, defVal, digits) => {
    const raw = document.getElementById(id)?.value;
    const parsed = parseFloat(raw);
    return Number(isNaN(parsed) ? defVal : parsed).toFixed(digits);
  };
  const normInt = (id, defVal) => {
    const raw = document.getElementById(id)?.value;
    const parsed = parseInt(raw, 10);
    return String(isNaN(parsed) ? defVal : parsed);
  };
  return JSON.stringify({
    enable_proactive_reminder: Boolean(document.getElementById("psEnableProactive")?.checked),
    enable_context_banner: Boolean(document.getElementById("psEnableBanner")?.checked),
    wakeup_mode: document.getElementById("psWakeupMode")?.value || "auto",
    enable_course_reminders: Boolean(document.getElementById("psEnableCourseRem")?.checked),
    enable_schedule_reminders: Boolean(document.getElementById("psEnableSchedRem")?.checked),
    enable_daily_task_reminders: Boolean(document.getElementById("psEnableDailyRem")?.checked),
    default_course_advance_min: parseAdvanceMinutes(document.getElementById("psDefaultCourseAdv")?.value, 30),
    default_schedule_advance_min: parseAdvanceMinutes(document.getElementById("psDefaultSchedAdv")?.value, 30),
    quiet_hours: document.getElementById("psQuietHours")?.value.trim() || "",
    mute_hard_reminders_in_quiet: Boolean(document.getElementById("psMuteHardQuiet")?.checked),
    pause_jev_during_busy: Boolean(document.getElementById("psPauseBusy")?.checked),
    enable_jev_sentinel: Boolean(document.getElementById("psEnableJev")?.checked),
    jev_provider_id: document.getElementById("psJevProviderSelect")?.value || "",
    jev_protocol: "auto",
    jev_threshold: normFloat("psJevThreshold", 0.65, 2),
    jev_check_interval_min: normInt("psJevInterval", 45),
    chat_cooldown_hours: normFloat("psCooldownHours", 3.0, 2),
    jev_timeout_sec: normInt("psJevTimeout", 25),
    jev_context_turns: normInt("psJevContextTurns", 4),
    max_daily_proactive: normInt("psMaxDailyProactive", 0),
    jev_fallback_to_main_llm: Boolean(document.getElementById("psJevFallback")?.checked),
    jev_api_base: document.getElementById("psJevApiBase")?.value.trim() || "",
    jev_model: document.getElementById("psJevModel")?.value.trim() || "",
    jev_api_key_input: document.getElementById("psJevApiKey")?.value.trim() || "",
    clear_jev_key_pending: Boolean(state.clearJevKeyPending),
    health_integration_enabled: Boolean(document.getElementById("psHealthEnabled")?.checked),
    health_rest_dnd_enabled: Boolean(document.getElementById("psHealthRestDnd")?.checked),
    health_snapshot_path: document.getElementById("psHealthSnapshotPath")?.value.trim() || "",
    health_snapshot_ttl_min: normInt("psHealthTtlMin", 240),
  });
}

function syncSettingsDirtyState() {
  if (!state.settingsBaseline) {
    setSettingsDirty(false);
    return;
  }
  setSettingsDirty(readSettingsFormSnapshot() !== state.settingsBaseline);
}

function handleClearJevKey() {
  state.clearJevKeyPending = true;
  const keyEl = document.getElementById("psJevApiKey");
  const statusEl = document.getElementById("psJevKeyStatus");
  if (keyEl) keyEl.value = "";
  if (statusEl) statusEl.textContent = "（将在保存后清空）";
  syncSettingsDirtyState();
  showToast("已标记清空独立 API Key，点击“保存设置”生效", "info");
}

async function handleRescanJudgeSources() {
  try {
    const res = await callBridgeApi("proactive/settings", "POST", { action: "rescan" });
    const data = res?.data || res;
    if (data.jev_mode) state.jevMode = data.jev_mode;
    if (data.wakeup_mode_info) state.wakeupModeInfo = data.wakeup_mode_info;
    if (data.health_status) state.healthStatus = data.health_status;
    if (Array.isArray(data.available_providers)) state.availableProviders = data.available_providers;
    renderTopbar();
    renderProactiveTab();
    showToast(
      `扫描完成：发现 ${data.jev_mode?.decision_source_count ?? 0} 个专用决策模型`,
      "success"
    );
  } catch (err) {
    showToast(`重新扫描失败: ${err.message || err}`, "error");
  }
}

async function handleSaveProactiveSettings(e) {
  e.preventDefault();
  const rawKeyInput = document.getElementById("psJevApiKey")?.value.trim() || "";
  const payload = {
    action: "save",
    enable_proactive_reminder: document.getElementById("psEnableProactive").checked,
    enable_course_reminders: document.getElementById("psEnableCourseRem")?.checked ?? true,
    enable_schedule_reminders: document.getElementById("psEnableSchedRem")?.checked ?? true,
    enable_daily_task_reminders: document.getElementById("psEnableDailyRem")?.checked ?? true,
    default_course_advance_min: parseAdvanceMinutes(document.getElementById("psDefaultCourseAdv")?.value, 30),
    default_schedule_advance_min: parseAdvanceMinutes(document.getElementById("psDefaultSchedAdv")?.value, 30),
    enable_context_banner: document.getElementById("psEnableBanner").checked,
    wakeup_mode: document.getElementById("psWakeupMode")?.value || "auto",
    jev_provider_id: document.getElementById("psJevProviderSelect")?.value || "",
    jev_protocol: "auto",
    jev_threshold: parseFloat(document.getElementById("psJevThreshold")?.value || "0.65") || 0.65,
    jev_api_base: document.getElementById("psJevApiBase")?.value.trim() || "",
    jev_model: document.getElementById("psJevModel")?.value.trim() || "",
    quiet_hours: document.getElementById("psQuietHours").value.trim(),
    mute_hard_reminders_in_quiet: document.getElementById("psMuteHardQuiet").checked,
    pause_jev_during_busy: document.getElementById("psPauseBusy").checked,
    enable_jev_sentinel: document.getElementById("psEnableJev").checked,
    jev_fallback_to_main_llm: document.getElementById("psJevFallback").checked,
    jev_check_interval_min: parseInt(document.getElementById("psJevInterval").value, 10) || 45,
    chat_cooldown_hours: parseFloat(document.getElementById("psCooldownHours").value) || 3.0,
    jev_timeout_sec: parseInt(document.getElementById("psJevTimeout")?.value, 10) || 25,
    jev_context_turns: parseInt(document.getElementById("psJevContextTurns")?.value, 10) || 4,
    max_daily_proactive: Math.min(20, Math.max(0, parseInt(document.getElementById("psMaxDailyProactive")?.value || "0", 10) || 0)),
    health_integration_enabled: Boolean(document.getElementById("psHealthEnabled")?.checked),
    health_rest_dnd_enabled: Boolean(document.getElementById("psHealthRestDnd")?.checked),
    health_snapshot_path: document.getElementById("psHealthSnapshotPath")?.value.trim() || "",
    health_snapshot_ttl_min: Math.min(1440, Math.max(10, parseInt(document.getElementById("psHealthTtlMin")?.value || "240", 10) || 240)),
  };
  if (state.clearJevKeyPending) {
    payload.clear_jev_api_key = true;
  } else if (rawKeyInput) {
    payload.jev_api_key = rawKeyInput;
  }
  try {
    const res = await callBridgeApi("proactive/settings", "POST", payload);
    const data = res?.data || res;
    if (data.settings) state.settings = { ...state.settings, ...data.settings };
    if (data.session_state) state.sessionState = data.session_state;
    if (typeof data.proactive_running === "boolean") state.proactiveRunning = data.proactive_running;
    if (data.jev_mode) state.jevMode = data.jev_mode;
    if (data.wakeup_mode_info) state.wakeupModeInfo = data.wakeup_mode_info;
    if (data.health_status) state.healthStatus = data.health_status;
    if (Array.isArray(data.available_providers)) state.availableProviders = data.available_providers;
    if (Array.isArray(data.courses)) state.courses = data.courses;
    if (Array.isArray(data.events)) state.events = data.events;
    if (data.advance_sync) state.advanceSync = data.advance_sync;
    if (data.today_overview && state.todayDate === formatDateYMD(new Date())) {
      state.dayOverview = data.today_overview;
    } else {
      await loadDayOverview();
    }
    state.clearJevKeyPending = false;
    setSettingsDirty(false);
    renderTopbar();
    renderScheduleGrid();
    renderAllCoursesList();
    renderEventsList();
    renderTodayView();
    renderProactiveTab();
    showToast("全部设置已保存并已联动刷新课表、日程与今日时间轴", "success");
  } catch (err) {
    showToast(`保存设置失败: ${err.message || err}`, "error");
  }
}

async function handleTestJudge() {
  const box = document.getElementById("testJudgeResult");
  showToast("正在调用决策模型评估当前状态...", "info");
  try {
    const res = await callBridgeApi("proactive/test_judge", "POST", {});
    const data = res?.data || res;
    if (box) {
      box.style.display = "block";
      const isLlmProto = String(data.protocol || "") === "openai_chat" || String(data.protocol || "") === "astrbot_llm";
      const probTxt = typeof data.probability === "number" ? `${(data.probability * 100).toFixed(1)}%` : "N/A";
      const hasScore = typeof data.score === "number" && Number.isFinite(data.score);
      const scoreTxt = hasScore ? String(Number(data.score.toFixed(2))) : escapeHtml(String(data.score ?? "-"));
      const verdict =
        data.parse_error || data.truncated
          ? "⚠️ 模型输出截断或 JSON 解析失败"
          : data.should_reach_out
          ? "✅ 达到阈值，建议主动搭话"
          : "⏸️ 未达阈值或暂不打扰";
      const metricLine = isLlmProto
        ? `意愿分 (LLM)：<b>${probTxt}</b>（阈值 ${data.threshold}）｜方向：<code>${escapeHtml(
            data.topic_category || "-"
          )}</code>${hasScore ? `｜时机分：${scoreTxt}` : ""}`
        : `概率 (noul)：<b>${probTxt}</b>（阈值 ${data.threshold}）｜方向：<code>${escapeHtml(
            data.topic_category || "-"
          )}</code>｜时机分：${scoreTxt}`;
      const preflight = data.preflight || null;
      const preflightHtml = preflight
        ? preflight.would_block
          ? `<div class="judge-preflight-banner is-blocked">🛡️ 真实巡检拦截提示：${escapeHtml(
              preflight.summary || ""
            )}（本次试测仅强制调用模型验通，真实后台巡检不会触发发送）</div>`
          : `<div class="judge-preflight-banner is-pass">🟢 真实巡检前置检查：${escapeHtml(
              preflight.summary || ""
            )}</div>`
        : "";
      const turnsCnt = Number.isFinite(Number(data.recent_turns_count)) ? Number(data.recent_turns_count) : 0;
      const cfgTurns = Number.isFinite(Number(data.context_turns)) ? Number(data.context_turns) : 4;
      const hm = data.health_meta && typeof data.health_meta === "object" ? data.health_meta : null;
      const healthLine = hm
        ? `\n💓 健康联动：${
            hm.loaded
              ? `已读取 ${Number(hm.metric_count || 0)} 项最新指标（同步于 ${escapeHtml(hm.sync_age_label || "未知")} · ${
                  Array.isArray(hm.fresh_events) && hm.fresh_events.length
                    ? `${hm.fresh_events.length} 条重点事件`
                    : "0 条异常事件"
                }${hm.rest_suppressed ? " · 休息防打扰将拦截" : ""}）`
              : `已降级（${escapeHtml(hm.reason || hm.status || "unavailable")}）`
          }`
        : "";
      const statusCardHtml = data.status_card
        ? `<details class="judge-status-card-details">` +
          `<summary>📋 展开本次发给决策模型的完整状态卡（已读取 ${turnsCnt} 条近期对话 / 上限 ${cfgTurns} 轮）</summary>` +
          `<pre class="log-detail-pre">${escapeHtml(data.status_card)}</pre>` +
          `</details>`
        : "";
      box.innerHTML =
        `${preflightHtml}` +
        `<strong>🧪 判别试测结果：${verdict}</strong>\n` +
        `来源：${escapeHtml(data.source_label || "")}｜耗时：${data.latency_ms ?? 0}ms\n` +
        `${metricLine}` +
        `${healthLine}\n` +
        `说明：${escapeHtml(data.verdict_explain || data.reason || "")}${
          data.inner_thought ? "\n💭 内心权衡：" + escapeHtml(data.inner_thought) : ""
        }${
          data.topic_hint ? "\n切入建议：" + escapeHtml(data.topic_hint) : ""
        }` +
        `${statusCardHtml}`;
    }
    showToast("判断模型试测完成", "success");
  } catch (err) {
    if (box) {
      box.style.display = "block";
      box.innerHTML = `<strong>❌ 判别试测失败</strong>：${escapeHtml(err.message || String(err))}`;
    }
    showToast(`判别试测失败: ${err.message || err}`, "error");
  }
}

async function handlePinSession(pin) {
  const umo = document.getElementById("proactiveSessionSelect")?.value || "";
  try {
    const res = await callBridgeApi("proactive/settings", "POST", {
      action: pin ? "pin_session" : "unpin_session",
      umo,
    });
    const data = res?.data || res;
    if (data.session_state) state.sessionState = data.session_state;
    if (data.health_status) state.healthStatus = data.health_status;
    renderProactiveTab();
    showToast(pin ? "已锁定目标推送会话" : "已解除会话锁定", "success");
  } catch (err) {
    showToast(`操作失败: ${err.message || err}`, "error");
  }
}

async function handleTestWakeup() {
  const box = document.getElementById("testWakeupResult");
  const noteInput = document.getElementById("testWakeupNoteInput");
  const customNote = noteInput ? noteInput.value.trim() : "";
  showToast("正在加载完整人设并推送测试消息...", "info");
  try {
    const res = await callBridgeApi("proactive/test_wakeup", "POST", customNote ? { note: customNote } : {});
    const data = res?.data || res;
    if (box) {
      box.style.display = "block";
      const engLabel =
        data.wakeup_engine === "agent_run_turn"
          ? "官方 Agent 工作流"
          : data.wakeup_engine === "legacy_llm"
          ? "经典直连模式"
          : "";
      const engHtml = engLabel ? `｜引擎：<code>${escapeHtml(engLabel)}</code>` : "";
      box.innerHTML = `<strong>✅ 推送成功</strong>（目标：<code>${escapeHtml(data.umo || "")}</code>${engHtml}）\n\n${escapeHtml(
        data.preview || ""
      )}`;
    }
    showToast("已成功发送测试唤醒消息", "success");
  } catch (err) {
    if (box) {
      box.style.display = "block";
      box.innerHTML = `<strong>❌ 唤醒失败</strong>：${escapeHtml(err.message || String(err))}`;
    }
    showToast(`唤醒失败: ${err.message || err}`, "error");
  }
}

function openEditEventModal(evt) {
  const modal = document.getElementById("editEventModal");
  if (!modal || !evt) return;
  document.getElementById("editEvtId").value = evt.id || "";
  document.getElementById("editEvtTitle").value = evt.title || "";
  document.getElementById("editEvtDate").value = evt.date || formatDateYMD(new Date());
  document.getElementById("editEvtStartTime").value = evt.start_time || "";
  document.getElementById("editEvtEndTime").value = evt.end_time || "";
  document.getElementById("editEvtLocation").value = evt.location || "";
  document.getElementById("editEvtNote").value = evt.note || "";
  document.getElementById("editEvtRemind").checked = evt.remind !== false;
  document.getElementById("editEvtAdvance").value = String(
    evt.advance_min !== undefined && evt.advance_min !== null ? Number(evt.advance_min) : 30
  );
  if (document.getElementById("editEvtImportant")) {
    document.getElementById("editEvtImportant").checked = Boolean(evt.is_important);
  }
  if (document.getElementById("editEvtRemindDays")) {
    document.getElementById("editEvtRemindDays").value = String(Number(evt.remind_days_before || 0));
  }
  modal.style.display = "flex";
}

async function handleEditEventSubmit(e) {
  e.preventDefault();
  const id = document.getElementById("editEvtId").value.trim();
  const title = document.getElementById("editEvtTitle").value.trim();
  const date = document.getElementById("editEvtDate").value.trim();
  if (!id || !date || !title) return showToast("请填写完整日期与标题", "error");
  const start_time = document.getElementById("editEvtStartTime").value.trim();
  const end_time = document.getElementById("editEvtEndTime").value.trim();
  const location = document.getElementById("editEvtLocation").value.trim();
  const note = document.getElementById("editEvtNote").value.trim();
  const remind = document.getElementById("editEvtRemind").checked;
  const advance_min = parseAdvanceMinutes(
    document.getElementById("editEvtAdvance").value,
    state.settings?.default_schedule_advance_min ?? 30
  );
  const is_important = Boolean(document.getElementById("editEvtImportant")?.checked);
  const remind_days_before = Math.max(
    0,
    Math.min(30, parseInt(document.getElementById("editEvtRemindDays")?.value || "0", 10) || 0)
  );
  try {
    const res = await callBridgeApi("events/save", "POST", {
      action: "save",
      event: {
        id,
        date,
        type: "custom_event",
        title,
        start_time,
        end_time,
        location,
        note,
        remind,
        advance_min,
        is_important,
        remind_days_before,
      },
    });
    const data = res?.data || res;
    if (Array.isArray(data.events)) state.events = data.events;
    closeModal("editEventModal");
    showToast("单次日程已更新", "success");
    await Promise.all([loadEvents(), loadDayOverview()]);
  } catch (err) {
    showToast(`更新日程失败: ${err.message || err}`, "error");
  }
}

async function handleExportFullBackup() {
  try {
    const res = await callBridgeApi("proactive/settings", "POST", { action: "export_full_backup" });
    const data = res?.data || res;
    const content = data.content || JSON.stringify(data.backup || {}, null, 2);
    const filename = data.filename || `mindful_mate_full_backup_${formatDateYMD(new Date())}.json`;
    const blob = new Blob([content], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast(data.message || `已下载全量备份：${filename}`, "success");
  } catch (err) {
    showToast(`导出备份失败: ${err.message || err}`, "error");
  }
}

async function handleImportFullBackupFile(file) {
  try {
    const text = await file.text();
    const res = await callBridgeApi("proactive/settings", "POST", {
      action: "import_full_backup",
      content: text,
    });
    const data = res?.data || res;
    showToast(data.message || "全量备份恢复成功", "success");
    await Promise.all([loadOverview(false), loadEvents()]);
  } catch (err) {
    showToast(`恢复备份失败: ${err.message || err}`, "error");
  }
}

// ==================== 初始化入口 ====================

async function initApp() {
  bindUIEvents();

  const bridge = await waitForBridge(600);
  if (bridge) {
    try {
      if (typeof bridge.ready === "function") {
        const ctx = await bridge.ready();
        applyThemeFromContext(ctx);
      }
      if (typeof bridge.onContext === "function") {
        bridge.onContext((ctx) => {
          applyThemeFromContext(ctx);
        });
      }
    } catch (err) {
      console.warn("Bridge 初始化警告:", err);
    }
  }

  await Promise.all([loadOverview(false), loadEvents()]);
}

initApp();
