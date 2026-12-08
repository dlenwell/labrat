/**
 * @fileoverview The wall display pairing page (/display): asks whether an
 * administrator has entered this screen's code, then opens Observations.
 *
 * Polls `/display/status` every few seconds (the page's `data-refresh`).
 * Paired: go where the reply says. Expired: reload for a new code. A
 * failed request just tries again, so a server restart needs no keyboard.
 * @copyright 2026 LabRat contributors
 * @license Apache-2.0
 * SPDX-License-Identifier: Apache-2.0
 */

/**
 * Start asking whether this display has been paired.
 *
 * @param {Document} doc - The page.
 * @param {Location} place - Where to navigate.
 * @returns {Function|null} One check, for tests; null without the page.
 */
function bindDisplayPairing(doc, place) {
  const card = doc.querySelector(".display-pairing[data-status]");
  if (!card) return null;
  const seconds = Number(card.dataset.refresh) || 3;
  const check = async () => {
    try {
      const reply = await labratJson(card.dataset.status);
      if (reply.state === "paired" && typeof reply.next === "string" && reply.next.startsWith("/") && !reply.next.startsWith("//")) {
        place.assign(reply.next);
        return;
      }
      if (reply.state === "expired") {
        place.reload();
        return;
      }
    } catch {
      // The server may be restarting; ask again next time.
    }
    setTimeout(check, seconds * 1000);
  };
  setTimeout(check, seconds * 1000);
  return check;
}

bindDisplayPairing(document, location);
