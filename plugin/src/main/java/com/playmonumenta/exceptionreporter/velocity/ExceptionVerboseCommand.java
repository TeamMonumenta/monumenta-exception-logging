// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Byron Marohn

package com.playmonumenta.exceptionreporter.velocity;

import com.playmonumenta.exceptionreporter.ExceptionReporter;
import com.velocitypowered.api.command.SimpleCommand;
import net.kyori.adventure.text.Component;

class ExceptionVerboseCommand implements SimpleCommand {
	@Override
	public void execute(Invocation invocation) {
		invocation.source().sendMessage(Component.text("exception-logging verbose=" + ExceptionReporter.toggleVerbose()));
	}

	@Override
	public boolean hasPermission(Invocation invocation) {
		return invocation.source().hasPermission("monumenta.exceptverbose");
	}
}
