// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Byron Marohn

package com.playmonumenta.exceptionreporter;

import org.apache.logging.log4j.LogManager;
import org.jetbrains.annotations.Nullable;
import org.slf4j.Logger;

/**
 * Platform-independent reporter: owns the HTTP sender and the Log4j2 appender. Each platform
 * entry point creates one of these on enable and calls {@link #stop()} on disable. Nothing in
 * this package may reference Bukkit or Velocity types, since it is loaded on both.
 */
public final class ExceptionReporter {
	public static volatile boolean verbose = false;

	private final HttpSender mSender;
	private final ExceptionAppender mAppender;

	private ExceptionReporter(String ingestUrl, ReporterConfig config, Logger logger) {
		mSender = new HttpSender(ingestUrl, config.ingestToken(), logger);
		mAppender = new ExceptionAppender(config.serverName(), mSender, config.minLevel(), logger);
		mAppender.start();

		// Attach directly to the core root Logger so the appender receives events from the
		// server's own logging context regardless of which classloader is calling.
		// LogManager.getContext(false) can return a child context when called from a
		// plugin classloader, causing the appender to miss server-level events.
		rootLogger().addAppender(mAppender);
	}

	/**
	 * Starts reporting if the config has a usable ingest URL.
	 *
	 * @return the running reporter, or null if reporting is disabled
	 */
	public static @Nullable ExceptionReporter start(ReporterConfig config, Logger logger) {
		verbose = config.verbose();
		String ingestUrl = config.ingestUrl();
		if (ingestUrl == null) {
			return null;
		}
		return new ExceptionReporter(ingestUrl, config, logger);
	}

	public void stop() {
		rootLogger().removeAppender(mAppender);
		mAppender.stop();
		mSender.shutdown();
	}

	/**
	 * Logs a {@link SyntheticTestException} at ERROR so it flows through the real appender
	 * pipeline. Backs the platform test commands.
	 */
	public static void logTestException(Logger logger) {
		if (verbose) {
			logger.info("[verbose] test command throwing synthetic exception through appender pipeline");
		}
		logger.error("Synthetic test exception from test command",
			new SyntheticTestException("Synthetic test exception from test command"));
	}

	/** Flips verbose logging and returns the new state. */
	public static boolean toggleVerbose() {
		verbose = !verbose;
		return verbose;
	}

	private static org.apache.logging.log4j.core.Logger rootLogger() {
		return (org.apache.logging.log4j.core.Logger) LogManager.getRootLogger();
	}
}
