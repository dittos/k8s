# frozen_string_literal: true

persistent_timeout ENV.fetch('PERSISTENT_TIMEOUT') { 20 }.to_i

max_threads_count = ENV.fetch('MAX_THREADS') { 5 }.to_i
min_threads_count = ENV.fetch('MIN_THREADS') { max_threads_count }.to_i
threads min_threads_count, max_threads_count

if ENV['SOCKET']
  bind "unix://#{ENV['SOCKET']}"
else
  bind "tcp://#{ENV.fetch('BIND', '127.0.0.1')}:#{ENV.fetch('PORT', 3000)}"
end

workers ENV.fetch('WEB_CONCURRENCY') { 2 }.to_i

preload_app!

sidekiq = nil
after_booted do
  def parse_config(path)
    erb = ERB.new(File.read(path), trim_mode: "-")
    erb.filename = File.expand_path(path)
    require "yaml"
    opts = YAML.safe_load(erb.result, permitted_classes: [Symbol], aliases: true) || {}

    if opts.respond_to? :deep_symbolize_keys!
      opts.deep_symbolize_keys!
    else
      symbolize_keys_deep!(opts)
    end

    opts = opts.merge(opts.delete(:production) || {})
    opts.delete(:strict)

    opts
  end

  sidekiq = Sidekiq.configure_embed do |config|
    cfg = parse_config("config/sidekiq.yml")
    config.merge! cfg
    config.concurrency = 2
    config.queues = cfg[:queues]
    puts config.inspect
  end
  sidekiq.run
end

after_stopped do
  sidekiq&.stop
end

plugin :tmp_restart

set_remote_address(proxy_protocol: :v1) if ENV['PROXY_PROTO_V1'] == 'true'
