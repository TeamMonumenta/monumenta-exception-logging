import net.minecrell.pluginyml.bukkit.BukkitPluginDescription

plugins {
	id("com.playmonumenta.gradle-config") version "3+"
}

dependencies {
	compileOnly(libs.gson)
	compileOnly(libs.log4jCore)
	compileOnly(libs.monumentaNetworkRelay)
	compileOnly(libs.velocity)
	annotationProcessor(libs.velocity)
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
}
