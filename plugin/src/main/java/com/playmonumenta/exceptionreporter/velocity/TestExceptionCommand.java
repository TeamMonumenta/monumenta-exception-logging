// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Byron Marohn

package com.playmonumenta.exceptionreporter.velocity;

import com.playmonumenta.exceptionreporter.ExceptionReporter;
import com.velocitypowered.api.command.SimpleCommand;
import net.kyori.adventure.text.Component;
import org.slf4j.Logger;

class TestExceptionCommand implements SimpleCommand {
	private final Logger mLogger;

	TestExceptionCommand(Logger logger) {
		mLogger = logger;
	}

	@Override
	public void execute(Invocation invocation) {
		ExceptionReporter.logTestException(mLogger);
		invocation.source().sendMessage(Component.text("Test exception dispatched through exception pipeline"));
	}

	@Override
	public boolean hasPermission(Invocation invocation) {
		return invocation.source().hasPermission("monumenta.excepttest");
	}
}
