// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Byron Marohn

package com.playmonumenta.exceptionreporter.paper;

import com.playmonumenta.exceptionreporter.ExceptionReporter;
import java.util.List;
import org.bukkit.command.Command;
import org.bukkit.command.CommandSender;

class ExceptionVerboseCommand extends Command {

	ExceptionVerboseCommand() {
		super("exceptverbose",
			"Toggle verbose exception-logging output",
			"/exceptverbose",
			List.of());
		setPermission("monumenta.exceptverbose");
	}

	@Override
	public boolean execute(CommandSender sender, String label, String[] args) {
		if (!testPermission(sender)) {
			return true;
		}

		sender.sendMessage("exception-logging verbose=" + ExceptionReporter.toggleVerbose());
		return true;
	}
}
