// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Byron Marohn

package com.playmonumenta.exceptionreporter.paper;

import com.playmonumenta.exceptionreporter.ExceptionReporter;
import java.util.List;
import org.bukkit.command.Command;
import org.bukkit.command.CommandSender;
import org.slf4j.Logger;

class TestExceptionCommand extends Command {
	private final Logger mLogger;

	TestExceptionCommand(Logger logger) {
		super("excepttest",
			"Send a synthetic test exception to the ingest service",
			"/excepttest",
			List.of());
		setPermission("monumenta.excepttest");
		mLogger = logger;
	}

	@Override
	public boolean execute(CommandSender sender, String label, String[] args) {
		if (!testPermission(sender)) {
			return true;
		}

		ExceptionReporter.logTestException(mLogger);
		sender.sendMessage("Test exception dispatched through exception pipeline");
		return true;
	}
}
