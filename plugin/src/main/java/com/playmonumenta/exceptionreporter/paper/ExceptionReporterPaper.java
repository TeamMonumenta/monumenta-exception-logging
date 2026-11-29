// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Byron Marohn

package com.playmonumenta.exceptionreporter.paper;

import com.playmonumenta.exceptionreporter.BuildConstants;
import com.playmonumenta.exceptionreporter.ExceptionReporter;
import com.playmonumenta.exceptionreporter.ReporterConfig;
import org.bukkit.Bukkit;
import org.bukkit.command.CommandMap;
import org.bukkit.plugin.java.JavaPlugin;
import org.jetbrains.annotations.Nullable;

public class ExceptionReporterPaper extends JavaPlugin {
	private @Nullable ExceptionReporter mReporter;
	private @Nullable HeapDumpIntegration mHeapDumpIntegration;

	@Override
	public void onEnable() {
		ReporterConfig config = ReporterConfig.fromEnv(getSLF4JLogger());
		mReporter = ExceptionReporter.start(config, getSLF4JLogger());

		String ingestUrl = config.ingestUrl();
		String heaplogUrl = config.heaplogUrl();
		if (heaplogUrl != null && ingestUrl != null) {
			HeapDumpIntegration heapDump = new HeapDumpIntegration(config.serverName(), heaplogUrl, ingestUrl,
				config.ingestToken(), getLogger(), this);
			mHeapDumpIntegration = heapDump;
			getLogger().info("  HeapDump integration active (log watcher enabled)");
			if (config.autoHeapDump()) {
				tryRegisterAutoTrigger(heapDump);
			} else {
				getLogger().info("  HEAPLOG_AUTO_DUMP not set, auto-dump on LowMemoryEvent disabled");
			}
		} else if (heaplogUrl != null) {
			getLogger().warning("HEAPLOG_INGEST_URL is set but EXCEPTLOG_INGEST_URL is not, so heap dump integration is disabled.");
		}

		CommandMap commandMap = Bukkit.getCommandMap();
		commandMap.register(getName(), new TestExceptionCommand(getSLF4JLogger()));
		commandMap.register(getName(), new ExceptionVerboseCommand());

		getLogger().info("  Started: server=" + config.serverName() + " version=" + BuildConstants.VERSION);
	}

	private void tryRegisterAutoTrigger(HeapDumpIntegration heapDump) {
		try {
			if (Bukkit.getPluginManager().getPlugin("MonumentaNetworkRelay") != null) {
				Bukkit.getPluginManager().registerEvents(new NetworkRelayIntegration(heapDump), this);
				getLogger().info("  Auto-dump on LowMemoryEvent enabled (MonumentaNetworkRelay present)");
			} else {
				getLogger().warning("  HEAPLOG_AUTO_DUMP set but MonumentaNetworkRelay not found, auto-dump disabled");
			}
		} catch (NoClassDefFoundError e) {
			getLogger().warning("  HEAPLOG_AUTO_DUMP set but MonumentaNetworkRelay classes unavailable, auto-dump disabled");
		}
	}

	@Override
	public void onDisable() {
		if (mHeapDumpIntegration != null) {
			mHeapDumpIntegration.shutdown();
			mHeapDumpIntegration = null;
		}
		if (mReporter != null) {
			mReporter.stop();
			mReporter = null;
		}
	}
}
