class CatHerdr < Formula
  include Language::Python::Virtualenv

  desc "Terminal dashboard for Claude Code and Codex agents in tmux"
  homepage "https://github.com/aw-pr/cat-herdr"
  # The URL is proposed and the checksum is for the local rehearsal archive.
  # Confirm both against the uploaded archive at first publication.
  url "https://github.com/aw-pr/cat-herdr/releases/download/v0.1.0/cat_herdr-0.1.0.tar.gz"
  sha256 "5d2bc4960cc31f98d618b60c0cd86a4dccc0ba7333c566ceb737a5f47191eeb1"
  license "MIT"

  depends_on "python@3.12"
  depends_on "tmux"

  def install
    virtualenv_install_with_resources
    man1.install_symlink libexec/"share/man/man1/cat-herdr.1"
  end

  test do
    assert_match "Cat Herdr", shell_output("#{bin}/cat-herdr --help")
    assert_match version.to_s, shell_output("#{bin}/cat-herdr --version")
  end
end
