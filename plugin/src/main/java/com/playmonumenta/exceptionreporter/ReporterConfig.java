// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Byron Marohn

package com.playmonumenta.exceptionreporter;

import java.net.InetAddress;
import java.net.URI;
import java.net.URISyntaxException;
import java.net.UnknownHostException;
import org.apache.logging.log4j.Level;
import org.jetbrains.annotations.Nullable;
import org.slf4j.Logger;

/**
 * Settings read from the environment. Shared by every platform; see the README for what each
 * variable does.
 *
 * @param ingestUrl    validated exception ingest URL, or null if reporting is disabled
 * @param ingestToken  the tracker's shared ingest token, or null if unset
 * @param serverName   identity sent with every event
 * @param verbose      initial verbose-logging state
 * @param minLevel     lowest level reported; never OFF
 * @param heaplogUrl   heap-logger ingest URL, or null if unset
 * @param autoHeapDump whether a LowMemoryEvent should trigger a heap dump
 */
public record ReporterConfig(
	@Nullable String ingestUrl,
	@Nullable String ingestToken,
	String serverName,
	boolean verbose,
	Level minLevel,
	@Nullable String heaplogUrl,
	boolean autoHeapDump
) {
	public static ReporterConfig fromEnv(Logger logger) {
		String rawIngestUrl = System.getenv("EXCEPTLOG_INGEST_URL");
		String rawIngestToken = System.getenv("EXCEPTLOG_INGEST_TOKEN");
		String rawServerName = System.getenv("EXCEPTLOG_SERVER_NAME");
		String rawVerbose = System.getenv("EXCEPTLOG_VERBOSE");
		String rawMinLevel = System.getenv("EXCEPTLOG_MIN_LEVEL");
		String rawHeaplogUrl = System.getenv("HEAPLOG_INGEST_URL");
		String rawAutoHeapDump = System.getenv("HEAPLOG_AUTO_DUMP");

		boolean verbose = isTruthy(rawVerbose);
		boolean autoHeapDump = isTruthy(rawAutoHeapDump);

		// INFO rather than ERROR on purpose: most of what this tracker reports is
		// logged at WARN. See "Reporting threshold" in the README before changing it.
		//
		// Level.toLevel falls back to the default for an unrecognized name, so a typo
		// degrades to INFO rather than flooding or silencing the reporter. OFF would
		// be recognized, but silently disables reporting, so it is rejected below.
		Level minLevel = Level.toLevel(rawMinLevel == null ? "" : rawMinLevel.trim(), Level.INFO);
		if (minLevel.equals(Level.OFF)) {
			logger.warn("EXCEPTLOG_MIN_LEVEL=OFF would disable all reporting; using INFO. "
				+ "Unset EXCEPTLOG_INGEST_URL to disable the reporter instead.");
			minLevel = Level.INFO;
		}

		logger.info("  EXCEPTLOG_INGEST_URL=" + orNotSet(rawIngestUrl));
		logger.info("  EXCEPTLOG_INGEST_TOKEN=" + (rawIngestToken == null || rawIngestToken.isBlank() ? "(not set)" : "(set)"));
		logger.info("  EXCEPTLOG_SERVER_NAME=" + (rawServerName != null ? rawServerName : "(not set, will use hostname)"));
		logger.info("  EXCEPTLOG_VERBOSE=" + orNotSet(rawVerbose) + " → verbose=" + verbose);
		logger.info("  EXCEPTLOG_MIN_LEVEL=" + orNotSet(rawMinLevel) + " → minLevel=" + minLevel);
		logger.info("  HEAPLOG_INGEST_URL=" + orNotSet(rawHeaplogUrl));
		logger.info("  HEAPLOG_AUTO_DUMP=" + orNotSet(rawAutoHeapDump) + " → autoHeapDump=" + autoHeapDump);

		String serverName = rawServerName;
		if (serverName == null || serverName.isBlank()) {
			try {
				serverName = InetAddress.getLocalHost().getHostName();
			} catch (UnknownHostException e) {
				serverName = "unknown";
			}
		}

		String ingestUrl = null;
		if (rawIngestUrl == null || rawIngestUrl.isBlank()) {
			logger.warn("EXCEPTLOG_INGEST_URL not set, exception reporting disabled.");
		} else {
			try {
				new URI(rawIngestUrl);
				ingestUrl = rawIngestUrl;
			} catch (URISyntaxException e) {
				logger.error("EXCEPTLOG_INGEST_URL is not a valid URI: " + e.getMessage());
			}
		}

		String ingestToken = rawIngestToken == null || rawIngestToken.isBlank() ? null : rawIngestToken.trim();
		if (ingestUrl != null && ingestToken == null) {
			logger.warn("EXCEPTLOG_INGEST_TOKEN not set; a tracker that requires it will refuse every exception sent to it.");
		}

		String heaplogUrl = rawHeaplogUrl == null || rawHeaplogUrl.isBlank() ? null : rawHeaplogUrl;

		return new ReporterConfig(ingestUrl, ingestToken, serverName, verbose, minLevel, heaplogUrl, autoHeapDump);
	}

	private static boolean isTruthy(@Nullable String value) {
		return value != null && !value.isBlank() && !value.equalsIgnoreCase("false");
	}

	private static String orNotSet(@Nullable String value) {
		return value != null ? value : "(not set)";
	}
}
