package space.controlnet.minecraftmatrixbridge;

import net.neoforged.fml.config.ModConfig;

/** NeoForge 26.3 renamed COMMON to LOCAL; location and loading are unchanged. */
final class NeoForgeConfigType {
    static final ModConfig.Type GLOBAL_FILE = ModConfig.Type.LOCAL;

    private NeoForgeConfigType() {
    }
}
