// The connection in use, for surfaces that are not bound to a view's read
// (the Settings menu's Client tools dialog): main.tsx provides it, dialog
// code reads it. The object is the same one live reads send; it is never
// stored anywhere else from here.
import { createContext, createElement, useContext, type PropsWithChildren } from "react";
import type { Connection } from "./api";
import { connectionKey, endpointKey } from "./binding";
import { defaultConnection } from "./session";

const DEFAULT_CONNECTION_KEY = connectionKey(defaultConnection);

/** The untouched connection form of a first start: no saved connection, no
 * topology, no typed password, and the identity of `defaultConnection`. It is
 * shown as the connection in use, but the user did not choose it, so nothing
 * signs in to it until they open it (Use, Test connection, or a Query editor
 * session). isOpenedConnection combines this with that explicit signal. */
export function isUntouchedDefaultConnection(connection: Connection): boolean {
  return !connection.profile_id && !connection.group_name && !connection.password
    && connectionKey(connection) === DEFAULT_CONNECTION_KEY;
}

/** The endpoint a Use, a Test connection or a Query editor session opened
 * (binding.endpointKey of its connection key): what `openedKey` holds. */
export function openedEndpoint(connection: Connection): string {
  return endpointKey(connectionKey(connection));
}

/** Whether the connection in use is one the user opened in this window:
 * anything but the untouched default form, or that form's own endpoint after
 * the user opened exactly it. `openedKey` is the endpoint of the last opening
 * ("" when none), not a flag: a session that replaces the form without a
 * choice of the user (a save conflict, a restore) never matches it. */
export function isOpenedConnection(connection: Connection, openedKey: string): boolean {
  return !isUntouchedDefaultConnection(connection) || (openedKey !== "" && openedKey === openedEndpoint(connection));
}

/** Whether a Test of `tested` is the user opening the connection in use: the
 * same endpoint and the same password. The privileges read that follows signs
 * in with the connection in use, so a Test with a password typed in the form
 * (which the connection in use does not have) opens nothing: it would sign in
 * again without the password the user just typed. */
export function testOpens(tested: Connection, inUse: Connection): boolean {
  return openedEndpoint(tested) === openedEndpoint(inUse) && (tested.password || "") === (inUse.password || "");
}

const ConnectionInUseContext = createContext<Connection | null>(null);

export function ConnectionInUseProvider({ connection, connected = true, children }: PropsWithChildren<{
  connection: Connection;
  /** False while no connection is in use: the context reads null then. */
  connected?: boolean;
}>) {
  return createElement(ConnectionInUseContext.Provider, { value: connected ? connection : null }, children);
}

/** The connection in use, or null when none is (not connected yet). */
export function useConnectionInUse(): Connection | null {
  return useContext(ConnectionInUseContext);
}
