package space.controlnet.minecraftmatrixbridge;

import net.neoforged.fml.config.ModConfig;

/** NeoForge before 26.3: loaded from the global config directory and never synced. */
final class NeoForgeConfigType {
    static final ModConfig.Type GLOBAL_FILE = ModConfig.Type.COMMON;

    private NeoForgeConfigType() {
    }
}
