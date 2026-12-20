package space.controlnet.minecraftmatrixbridge;

import com.mojang.brigadier.arguments.ArgumentType;
import com.mojang.brigadier.arguments.StringArgumentType;

/** Minecraft before 26.4 takes plain Brigadier argument types. */
final class CommandArguments {
    private CommandArguments() {
    }

    static ArgumentType<String> string() {
        return StringArgumentType.string();
    }
}
