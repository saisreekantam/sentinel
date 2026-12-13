// Sentinel shop: CI/CD pipeline.
// GitHub push → unit tests → build images → integration tests → Docker Hub → Ansible deploy to Kubernetes → verify.
pipeline {
    agent any

    options {
        timestamps()
        disableConcurrentBuilds()          // deploys must never race on the cluster
        buildDiscarder(logRotator(numToKeepStr: '20'))
        timeout(time: 40, unit: 'MINUTES')
    }

    triggers {
        githubPush()                        // GitHub webhook (via tunnel) → "GitHub hook trigger for GITScm polling"
        pollSCM('H/2 * * * *')              // fallback when the webhook can't reach this machine
    }

    environment {
        // Jenkins runs as a macOS launchd service with a minimal PATH.
        PATH          = "/Applications/Docker.app/Contents/Resources/bin:/opt/homebrew/bin:/usr/local/bin:${env.PATH}"
        DOCKER_HOST   = "unix://${env.HOME}/.docker/run/docker.sock"
        REGISTRY      = 'saivenkat1507'
        SERVICES      = 'frontend orders payments inventory'
        KUBE_CONTEXT  = 'sentinel'
        CI_PROJECT    = "sentinel-ci-${env.BUILD_NUMBER}"
        FRONTEND_PORT = '18000'
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
                script {
                    env.GIT_SHA   = sh(script: 'git rev-parse --short=12 HEAD', returnStdout: true).trim()
                    env.IMAGE_TAG = env.GIT_SHA
                    currentBuild.description = "commit ${env.GIT_SHA}"
                }
                sh 'git log -1 --pretty="format:%h %an: %s"'
            }
        }

        stage('Unit tests') {
            steps {
                sh 'scripts/test.sh'
            }
            post {
                always { junit testResults: 'reports/junit-*.xml', allowEmptyResults: false }
            }
        }

        stage('Build images') {
            steps {
                sh '''
                    for svc in $SERVICES; do
                      docker build \
                        --build-arg SERVICE=$svc \
                        --build-arg GIT_SHA=$GIT_SHA \
                        --build-arg BUILD_NUMBER=$BUILD_NUMBER \
                        -t $REGISTRY/sentinel-$svc:$IMAGE_TAG \
                        -t $REGISTRY/sentinel-$svc:latest \
                        apps/
                    done
                '''
            }
        }

        stage('Integration tests') {
            steps {
                // The freshly built images, with real Postgres and Redis, in a throwaway Compose project.
                sh '''
                    docker compose -p $CI_PROJECT -f docker-compose.yml -f docker-compose.ci.yml \
                      up -d --no-build --wait --wait-timeout 180
                    SHOP_FRONTEND_URL=http://localhost:$FRONTEND_PORT \
                      .venv/bin/python -m pytest -q -p no:cacheprovider \
                      --junitxml=reports/junit-integration.xml tests/integration
                '''
            }
            post {
                always {
                    junit testResults: 'reports/junit-integration.xml', allowEmptyResults: true
                    sh 'docker compose -p $CI_PROJECT -f docker-compose.yml -f docker-compose.ci.yml down -v --remove-orphans || true'
                }
            }
        }

        stage('Push to Docker Hub') {
            steps {
                // Jenkins holds only a Vault AppRole; the Docker Hub token lives in Vault
                // (secret/ci/dockerhub) and is fetched for this stage alone.
                withCredentials([usernamePassword(credentialsId: 'vault-approle',
                                                  usernameVariable: 'VAULT_ROLE_ID',
                                                  passwordVariable: 'VAULT_SECRET_ID')]) {
                    // Throwaway docker config in the workspace: the token never reaches the macOS keychain.
                    sh '''
                        export DOCKER_CONFIG="$WORKSPACE/.docker"
                        mkdir -p "$DOCKER_CONFIG" && echo '{}' > "$DOCKER_CONFIG/config.json"
                        scripts/ci_vault_docker_login.sh
                        # Retry: uploads can time out on a slow link; layers already sent are skipped.
                        push() { for i in 1 2 3 4 5; do docker push -q "$1" && return 0; echo "push $1 failed (try $i), retrying"; sleep 15; done; return 1; }
                        for svc in $SERVICES; do
                          push $REGISTRY/sentinel-$svc:$IMAGE_TAG
                          push $REGISTRY/sentinel-$svc:latest
                        done
                        docker logout
                    '''
                }
            }
        }

        stage('Deploy to Kubernetes') {
            steps {
                // Ansible renders the manifests with this commit's image tag and applies them;
                // Kubernetes does a zero-downtime rolling update (maxUnavailable: 0).
                dir('ansible') {
                    sh 'ANSIBLE_VENV_PYTHON=$WORKSPACE/.venv/bin/python ansible-playbook deploy.yml'
                }
            }
        }

        stage('Verify deployment') {
            steps {
                sh '''
                    for svc in $SERVICES; do
                      running=$(kubectl --context $KUBE_CONTEXT -n shop exec deploy/$svc -- \
                        python -c "import json,urllib.request;print(json.load(urllib.request.urlopen('http://127.0.0.1:8000/version'))['git_sha'])")
                      echo "$svc is running commit $running"
                      test "$running" = "$GIT_SHA"
                    done
                    kubectl --context $KUBE_CONTEXT -n shop exec deploy/frontend -- \
                      python -c "import urllib.request;assert b'Sentinel Shop' in urllib.request.urlopen('http://127.0.0.1:8000/').read()"
                    kubectl --context $KUBE_CONTEXT -n shop get deploy,hpa
                '''
            }
        }
    }

    post {
        success {
            echo "Deployed commit ${env.GIT_SHA} (build ${env.BUILD_NUMBER})."
        }
        failure {
            echo "Pipeline failed for commit ${env.GIT_SHA}. Nothing past the failed stage ran."
        }
        always {
            sh 'rm -rf "$WORKSPACE/.docker" || true'
        }
    }
}
