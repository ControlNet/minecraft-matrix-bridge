package space.controlnet.minecraftmatrixbridge;

import com.mojang.brigadier.arguments.ArgumentType;
import net.minecraft.commands.arguments.StringArgument;

/** Minecraft 26.4 refuses to start with plain Brigadier argument types. */
final class CommandArguments {
    private CommandArguments() {
    }

    static ArgumentType<String> string() {
        return StringArgument.string();
    }
}
