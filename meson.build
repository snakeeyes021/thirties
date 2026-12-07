project('thirties',
          version: '0.3.0',
    meson_version: '>= 1.0.0',
  default_options: [ 'warning_level=2', 'werror=false', ],
)

i18n = import('i18n')
gnome = import('gnome')

pkgdatadir = get_option('prefix') / get_option('datadir') / meson.project_name()
install_subdir('thirties_core', install_dir: pkgdatadir)
# the agent demo's blueprint (thirties_core/agent_demo/): the app's docs go with it
install_subdir('docs', install_dir: pkgdatadir, exclude_directories: ['model_ladder'])
install_data('AGENTS.md', 'README.md', install_dir: pkgdatadir)

subdir('data')
subdir('src')
subdir('po')

gnome.post_install(
     glib_compile_schemas: true,
    gtk_update_icon_cache: true,
  update_desktop_database: true,
)
