// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Byron Marohn

package com.playmonumenta.exceptionreporter.velocity;

import com.google.inject.Inject;
import com.playmonumenta.exceptionreporter.BuildConstants;
import com.playmonumenta.exceptionreporter.ExceptionReporter;
import com.playmonumenta.exceptionreporter.ReporterConfig;
import com.velocitypowered.api.command.CommandManager;
import com.velocitypowered.api.event.Subscribe;
import com.velocitypowered.api.event.proxy.ProxyInitializeEvent;
import com.velocitypowered.api.event.proxy.ProxyShutdownEvent;
import com.velocitypowered.api.plugin.Plugin;
import com.velocitypowered.api.proxy.ProxyServer;
import org.jetbrains.annotations.Nullable;
import org.slf4j.Logger;

@Plugin(
	id = "monumenta-exception-reporter",
	name = "MonumentaExceptionReporter",
	version = BuildConstants.VERSION,
	url = "",
	description = "Reports logged exceptions to the Monumenta exception tracker",
	authors = {"Team Monumenta"}
)
public class ExceptionReporterVelocity {
	private final ProxyServer mServer;
	private final Logger mLogger;
	private @Nullable ExceptionReporter mReporter;

	@Inject
	public ExceptionReporterVelocity(ProxyServer server, Logger logger) {
		mServer = server;
		mLogger = logger;

		// Starting in the constructor, before ProxyInitializeEvent fires, means exceptions
		// from other plugins' constructors and init handlers are reported too. This is the
		// Velocity equivalent of load: STARTUP on Paper.
		ReporterConfig config = ReporterConfig.fromEnv(mLogger);
		mReporter = ExceptionReporter.start(config, mLogger);

		// Heap dump reporting depends on Bukkit (the scheduler, console command dispatch,
		// and a Bukkit LowMemoryEvent), so it only exists on Paper.
		if (config.heaplogUrl() != null || config.autoHeapDump()) {
			mLogger.warn("HEAPLOG_INGEST_URL / HEAPLOG_AUTO_DUMP are set, but heap dump reporting is not supported on Velocity; ignoring them.");
		}

		mLogger.info("  Started: server=" + config.serverName() + " version=" + BuildConstants.VERSION);
	}

	@Subscribe
	public void onProxyInitialize(ProxyInitializeEvent event) {
		// The "v" suffix keeps these from shadowing the backend server's commands of the
		// same name, which Velocity would otherwise intercept before forwarding.
		CommandManager commands = mServer.getCommandManager();
		commands.register(commands.metaBuilder("excepttestv").plugin(this).build(), new TestExceptionCommand(mLogger));
		commands.register(commands.metaBuilder("exceptverbosev").plugin(this).build(), new ExceptionVerboseCommand());
	}

	// Lowest priority runs last, so exceptions from other plugins' shutdown handlers are
	// still reported.
	@Subscribe(priority = Short.MIN_VALUE)
	public void onProxyShutdown(ProxyShutdownEvent event) {
		if (mReporter != null) {
			mReporter.stop();
			mReporter = null;
		}
	}
}
