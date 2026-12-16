/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

"use strict";

const AGENT_GROUP = "Agent F";
const AGENT_GROUP_COLOR = "orange";
const AGENT_TAB_TTL = 10 * 60 * 1000;

class CommandError extends Error {
  constructor(code, message, data) {
    super(message);
    this.code = code;
    this.data = data;
  }
}

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

// Tabs an agent used recently; the user's own input in them is reported as an event.
const agentTabs = new Map();

function touchTab(tabId) {
  agentTabs.set(tabId, Date.now());
}

// Tab groups Agent F created. Closing their last tab deletes them instead of saving them to History.
const agentGroups = new Set();

function isAgentTab(tabId) {
  const t = agentTabs.get(tabId);
  return t !== undefined && Date.now() - t < AGENT_TAB_TTL;
}

function summarizeTab(tab) {
  const summary = {
    id: tab.id,
    windowId: tab.windowId,
    index: tab.index,
    title: tab.title,
    url: tab.url,
    active: tab.active,
    pinned: tab.pinned,
    discarded: tab.discarded,
    status: tab.status,
    audible: tab.audible,
    incognito: tab.incognito,
  };
  if (tab.groupId !== undefined && tab.groupId !== -1) {
    summary.groupId = tab.groupId;
  }
  if (tab.cookieStoreId && tab.cookieStoreId !== "firefox-default" && !tab.incognito) {
    summary.cookieStoreId = tab.cookieStoreId;
  }
  if (tab.openerTabId !== undefined) {
    summary.openerTabId = tab.openerTabId;
  }
  return summary;
}

async function lastFocusedWindow() {
  try {
    return await browser.windows.getLastFocused({ windowTypes: ["normal"] });
  } catch (e) {
    return null;
  }
}

// Window ids, most recently focused first.
const windowFocusOrder = [];

function forgetWindowFocus(windowId) {
  const i = windowFocusOrder.indexOf(windowId);
  if (i !== -1) {
    windowFocusOrder.splice(i, 1);
  }
}

browser.windows.onFocusChanged.addListener(windowId => {
  if (windowId !== browser.windows.WINDOW_ID_NONE) {
    forgetWindowFocus(windowId);
    windowFocusOrder.unshift(windowId);
  }
});
browser.windows.onRemoved.addListener(forgetWindowFocus);

const TASKBAR_TABS_ID = "taskbar-tabs@mozilla.com";

// Windows that Taskbar Tabs gave to a single site. It moves other sites' tabs out of them, and brings the
// window it moves them to to the front, so agent tabs shouldn't open there.
async function taskbarWindowIds() {
  try {
    const ids = await browser.runtime.sendMessage(TASKBAR_TABS_ID, { type: "getTaskbarWindows" });
    return new Set(Array.isArray(ids) ? ids : []);
  } catch (e) {
    return new Set();
  }
}

// The window for a new agent tab: the last-focused normal window that isn't a Taskbar Tabs window, or null
// if there's none.
async function windowForNewTab() {
  const [windows, taskbar, last] = await Promise.all([
    browser.windows.getAll({ windowTypes: ["normal"] }),
    taskbarWindowIds(),
    lastFocusedWindow(),
  ]);
  if (last && !taskbar.has(last.id)) {
    return last.id;
  }
  const usable = windows.filter(w => !taskbar.has(w.id));
  if (!usable.length) {
    return null;
  }
  const sameKind = usable.filter(w => w.incognito === Boolean(last && last.incognito));
  const pool = sameKind.length ? sameKind : usable;
  const rank = w => {
    const i = windowFocusOrder.indexOf(w.id);
    return i === -1 ? Infinity : i;
  };
  pool.sort((a, b) => rank(a) - rank(b));
  return pool[0].id;
}

async function getTab(tabId) {
  try {
    return await browser.tabs.get(tabId);
  } catch (e) {
    throw new CommandError("no_such_tab", `Tab ${tabId} doesn't exist; it may have been closed.`);
  }
}

// A tab summary plus whether it's the tab the user has in front of them.
async function tabInfo(tabId) {
  const tab = await getTab(tabId);
  const summary = summarizeTab(tab);
  const focused = await lastFocusedWindow();
  summary.userTab = !!(tab.active && focused && focused.id === tab.windowId);
  return summary;
}
