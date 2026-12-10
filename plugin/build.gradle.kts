import net.minecrell.pluginyml.bukkit.BukkitPluginDescription

plugins {
	id("com.playmonumenta.gradle-config") version "5.10.0"
}

dependencies {
	compileOnly(libs.gson)
	compileOnly(libs.log4jCore)
	compileOnly(libs.monumentaNetworkRelay)
}

monumenta {
	name("MonumentaExceptionReporter")
	id("MonumentaExceptionReporter")
	paper(
		"com.playmonumenta.exceptionreporter.paper.ExceptionReporterPaper",
		BukkitPluginDescription.PluginLoadOrder.STARTUP,
		"1.18",
		softDepends = listOf("MonumentaNetworkRelay", "spark"),
	)
	velocity("3.3.0-SNAPSHOT", "com.playmonumenta.exceptionreporter")
}
