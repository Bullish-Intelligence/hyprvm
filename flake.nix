{
  description = "Boot a Hyprland home config in a headless VM, push config live, send keys, and take screenshots.";

  inputs.template.url = "git+ssh://git@github.com/Bullish-Intelligence/template-py.git?ref=refs/tags/2.4.0";

  outputs = { template, ... }: template.lib.mkOutputs { root = ./.; mainProgram = "hyprvm"; };
}
