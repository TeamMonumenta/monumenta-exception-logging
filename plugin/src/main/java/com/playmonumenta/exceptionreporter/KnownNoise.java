// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Byron Marohn

package com.playmonumenta.exceptionreporter;

import java.util.List;
import org.jetbrains.annotations.Nullable;

/**
 * Exceptions other software logs about connections that failed, which say nothing about our code
 * and only bury what does. Dropped before they are reported.
 */
final class KnownNoise {
	/**
	 * A logger, a class name ending, and text in the message of the exception or one of its causes.
	 * A null message part matches any message, for exceptions that never have one.
	 */
	private record Rule(String mLogger, String mClassSuffix, @Nullable String mMessagePart) {
	}

	private static final List<Rule> RULES = List.of(
		/* A player's connection to the proxy reset: they lost their connection or closed the game */
		new Rule("com.velocitypowered.proxy.connection.MinecraftConnection", "Errors$NativeIoException", "Connection reset by peer"),
		/* Scanners and broken clients on Votifier's port */
		new Rule("nuvotifier", "Errors$NativeIoException", "Connection reset by peer"),
		new Rule("nuvotifier", "DecoderException", "Could not decrypt data"),
		new Rule("nuvotifier", "CorruptedFrameException", "Could not decrypt data"),
		/* The proxy couldn't reach a shard, nearly always one that is restarting */
		new Rule("com.velocitypowered.proxy.connection.client.ConnectedPlayer", "AnnotatedConnectException", "Operation not permitted"),
		new Rule("com.velocitypowered.proxy.connection.client.ConnectedPlayer", "AnnotatedConnectException", "Connection refused"),
		new Rule("com.velocitypowered.proxy.connection.client.ConnectedPlayer", "QuietRuntimeException", "unexpectedly closed"),
		new Rule("com.velocitypowered.proxy.connection.client.ConnectedPlayer", "ReadTimeoutException", null),
		/* A player's packet arrived after their connection to a shard had closed */
		new Rule("com.velocitypowered.proxy.connection.MinecraftConnection", "IllegalStateException", "Not connected to server!")
	);

	private KnownNoise() {
	}

	static boolean matches(String loggerName, Throwable thrown) {
		for (Rule rule : RULES) {
			String messagePart = rule.mMessagePart();
			if (rule.mLogger().equals(loggerName)
				&& thrown.getClass().getName().endsWith(rule.mClassSuffix())
				&& (messagePart == null || messageContains(thrown, messagePart))) {
				return true;
			}
		}
		return false;
	}

	private static boolean messageContains(Throwable thrown, String part) {
		for (Throwable t = thrown; t != null; t = t.getCause()) {
			String message = t.getMessage();
			if (message != null && message.contains(part)) {
				return true;
			}
			if (t.getCause() == t) {
				break;
			}
		}
		return false;
	}
}
