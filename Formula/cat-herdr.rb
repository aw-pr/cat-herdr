class CatHerdr < Formula
  include Language::Python::Virtualenv

  desc "Terminal dashboard for Claude Code and Codex agents in tmux"
  homepage "https://github.com/aw-pr/cat-herdr"
  # Homebrew reads the copy in the aw-pr/homebrew-cat-herdr tap, so change
  # that one first. Both pin the first public commit until the v0.1.0
  # release archive exists.
  url "https://github.com/aw-pr/cat-herdr/archive/885c370ee2d977c8dcd216f083c95bc61e26eb9f.tar.gz"
  version "0.1.0"
  sha256 "40488d80cc523393d258113b242ebb949a8f9fcbaa89040ad950e5da32d78e6e"
  license "MIT"

  depends_on "python@3.12"
  depends_on "tmux"

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match "Cat Herdr", shell_output("#{bin}/cat-herdr --help")
    assert_match version.to_s, shell_output("#{bin}/cat-herdr --version")
  end
end
